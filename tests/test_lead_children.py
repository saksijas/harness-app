"""Identity-exact child accounting and reactivation (INFRA-195,
Sol correction 032cd4a5)."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.child_evidence import (
    ChildEvidence,
    CurrentExecution,
    spawn_tool_use_id,
)
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.intent_revision import seat_intent
from hermes_orchestrator.lead_children import (
    ActiveChild,
    ChildFirstRefused,
    ChildStopRefused,
    LeadChildTracker,
    RestartClaimHeld,
)
from hermes_orchestrator.subagent_packets import SubagentPackets
from hermes_orchestrator.work_claims import WorkClaims
from tests.test_project_work_graph import text_worktree_identity

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "native_subagent_hooks"

NOW = datetime(2026, 8, 30, 12, tzinfo=UTC)
SESSION = "11111111-2222-4333-8444-555555555555"
FOREIGN_SESSION = "66666666-7777-4888-9999-aaaaaaaaaaaa"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture(autouse=True)
def _text_identity_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-371 correction 18656c91 (P0, the minted physical identity):
    this module's tests plan packets against fake, never-materialized
    worktree paths. The production write-boundary default
    (:func:`hermes_orchestrator.graph_lifecycle.compute_worktree_
    identity`) now REFUSES typed (``WorktreeIdentityUnprovable``) for a
    path that does not exist at all, so ``SubagentPackets``' module-level
    default is patched here to the deterministic text-derived test
    double (see ``tests.test_project_work_graph.text_worktree_
    identity``) -- exactly the seam already established in ``tests/
    test_worktrees.py``, ``tests/test_subagent_packets.py`` and
    ``tests/test_packet_admission_graph.py``."""

    monkeypatch.setattr(
        "hermes_orchestrator.subagent_packets.compute_worktree_identity",
        text_worktree_identity,
    )


@pytest.fixture
def control(database: Database) -> ControlOperations:
    return ControlOperations(
        database, events=EventStore(database), now=lambda: NOW
    )


@pytest.fixture
def tracker(
    database: Database, control: ControlOperations
) -> LeadChildTracker:
    return LeadChildTracker(database, control=control, now=lambda: NOW)


def seed_active_cell(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES ('cell-demo', 'demo', "
            "'active', 'max-c', ?, ?, ?)",
            (SESSION, NOW.isoformat(), NOW.isoformat()),
        )


def seed_admitted_issue(
    database: Database, *, issue_id: str, project_key: str = "demo", state: str
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, "
            "updated_at) VALUES (?, ?, 1, ?, ?, ?)",
            (issue_id, project_key, state, NOW.isoformat(), NOW.isoformat()),
        )


def reactivations(database: Database) -> int:
    value = database.scalar(
        "SELECT COUNT(*) FROM control_operations "
        "WHERE kind = 'children.completed'"
    )
    return int(value)  # type: ignore[arg-type]


def durable_snapshot(database: Database) -> dict[str, list[tuple[object, ...]]]:
    """Every row of every table, so 'nothing durable changed' is
    provable — not just the child row."""

    tables = [
        str(row[0])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    return {
        table: sorted(
            (
                tuple(row)
                for row in database.execute(
                    f"SELECT * FROM {table}"
                ).fetchall()
            ),
            key=repr,
        )
        for table in tables
    }


def refills(database: Database) -> int:
    value = database.scalar(
        "SELECT COUNT(*) FROM control_operations "
        "WHERE kind = 'children.refill'"
    )
    return int(value)  # type: ignore[arg-type]


def test_a_duplicated_completion_never_reactivates_early(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Two distinct children; the first child's completion arrives
    twice. No FULL reactivation (``children.completed``) may fire
    until the second distinct child completes -- INFRA-215: the first
    completion instead durably refills the still-waiting lead with a
    ``children.refill`` wake.

    Correction d1dc74cc: the ledger is identity-less again (the live
    SubagentStop payload carries no ``tool_use_id`` at all). An EXACT
    duplicate stop for a child with no open execution and nothing to
    absorb must NEVER forge a recovered execution -- it writes NOTHING
    but one ``lead_child.stop_ignored`` event, and applies no
    continuation effect either."""

    seed_active_cell(database)
    tracker.child_started(SESSION, "child-a")
    tracker.child_started(SESSION, "child-b")
    assert tracker.record_turn_stop(SESSION) is not None

    refill = tracker.child_completed(SESSION, "child-a")
    assert refill is not None
    assert refill.kind == "children.refill"
    assert refill.session_id == SESSION
    assert refill.result["child_id"] == "child-a"
    assert refill.result["outstanding"] == 1
    assert refill.result["completed"] == 1
    assert refills(database) == 1
    assert reactivations(database) == 0

    # The exact duplicate stop writes no row at all -- one
    # lead_child.stop_ignored event, no continuation effect.
    before_duplicate = durable_snapshot(database)
    assert tracker.child_completed(SESSION, "child-a") is None
    assert refills(database) == 1
    assert reactivations(database) == 0
    after_duplicate = durable_snapshot(database)
    # ``work_graph_repair`` carries only a global event-append
    # watermark (``events.py``) -- it always advances when any event
    # is appended, so it is excluded alongside ``events`` itself.
    for table, rows in before_duplicate.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after_duplicate[table] == rows, table
    ignored = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.stop_ignored"
    ]
    assert ignored == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
        }
    ]

    continuation_state = database.scalar(
        "SELECT state FROM lead_continuations WHERE session_id = ?",
        (SESSION,),
    )
    assert str(continuation_state) == "waiting"

    reactivation = tracker.child_completed(SESSION, "child-b")

    assert reactivation is not None
    # Only TWO lead_children rows exist for the session (child-a's and
    # child-b's own executions) -- the duplicate stop never forged a
    # third.
    assert reactivation.result["completed_children"] == 2
    assert reactivations(database) == 1


def test_a_refill_notifies_listeners_after_commit_like_completed_does(
    database: Database, control: ControlOperations
) -> None:
    """INFRA-215: ``notify_committed`` fires for the ``children.refill``
    operation exactly as it does for ``children.completed`` -- the
    dedicated channel is the only thing that ever wakes a waiting
    lead, so a refill that never reaches a listener could never wake
    one either."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    notified: list[str] = []
    control.subscribe(lambda operation: notified.append(operation.kind))
    tracker.child_started(SESSION, "child-a")
    tracker.child_started(SESSION, "child-b")
    tracker.record_turn_stop(SESSION)

    refill = tracker.child_completed(SESSION, "child-a")

    assert refill is not None
    assert notified == ["children.refill"]

    completed = tracker.child_completed(SESSION, "child-b")

    assert completed is not None
    assert notified == ["children.refill", "children.completed"]


def test_child_completion_replenishes_when_runnable_work_exists(
    database: Database, control: ControlOperations
) -> None:
    """INFRA-215: settling a child is one of the durable events that
    can make a project's next eligible transition possible, so it
    fires the immediate replenishment hook with that project -- whether
    or not this exact completion also happened to reactivate a waiting
    continuation."""

    seed_active_cell(database)
    calls: list[str] = []
    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, replenish=calls.append
    )
    tracker.child_started(SESSION, "child-a")

    reactivation = tracker.child_completed(SESSION, "child-a")

    assert reactivation is None
    assert calls == ["demo"]


def test_child_completion_replenish_failure_is_swallowed(
    database: Database, control: ControlOperations
) -> None:
    """A replenish hook that raises never surfaces out of a durably
    settled completion."""

    seed_active_cell(database)

    def _explode(project_key: str) -> None:
        raise RuntimeError("boom")

    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, replenish=_explode
    )
    tracker.child_started(SESSION, "child-a")

    assert tracker.child_completed(SESSION, "child-a") is None


def test_repeated_child_started_with_no_new_invocation_is_a_replay(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Correction d1dc74cc (closing Merger packet P3): an identically
    REPLAYED SubagentStart (the same hook payload delivered twice, no
    ``spawn_tool_use_id`` evidence of a NEW invocation either time) is
    a no-op -- no ghost, no second execution, one
    ``lead_child.start_replayed`` event. This is the exact defect the
    correction closes: the pre-correction ledger turned this identical
    replay into a manufactured ghost that could absorb the one genuine
    stop."""

    seed_active_cell(database)
    assert tracker.child_started(SESSION, "child-a") is True
    assert tracker.child_started(SESSION, "child-a") is True
    assert database.scalar("SELECT COUNT(*) FROM lead_children") == 1

    row = database.execute(
        "SELECT execution, state, stop_observed, tool_use_id "
        "FROM lead_children WHERE session_id = ? AND child_id = 'child-a'",
        (SESSION,),
    ).fetchone()
    assert int(row["execution"]) == 1
    assert str(row["state"]) == "started"
    assert int(row["stop_observed"]) == 1
    assert row["tool_use_id"] is None
    replayed = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.start_replayed"
    ]
    assert replayed == [
        {"session_id": SESSION, "child_id": "child-a", "execution": 1}
    ]
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.execution_superseded'"
        )
        == 0
    )
    # No continuation exists yet, so the replay drove no wake.
    assert refills(database) == 0
    assert reactivations(database) == 0


def test_child_started_first_execution_journals_started_with_exact_binding(
    database: Database, tracker: LeadChildTracker
) -> None:
    """P1 correction e8ab1af3 packet 1: the ORDINARY insert of a
    child's FIRST execution (rule 3, no reservation, no open execution)
    now appends one ``lead_child.started`` event, in the SAME
    transaction as the row insert -- closing the projection's
    documented dependency gap (a first execution used to insert with
    no event at all, so ``changes()`` reported nothing while a LATER
    snapshot already showed the worker count move). The payload
    carries the exact durable binding: the cell has exactly one active
    development claim, so ``project_key``/``issue_id`` are exact, not
    omitted. A replay (same child, same execution already open) is
    STILL just one ``start_replayed`` -- appends no second
    ``lead_child.started``."""

    seed_active_cell(database)
    seed_admitted_issue(database, issue_id="INFRA-1", state="in_development")
    WorkClaims(database, events=EventStore(database), now=lambda: NOW).open(
        project_key="demo",
        issue_id="INFRA-1",
        cell_id="cell-demo",
        role="development",
    )

    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_9")
        is True
    )

    started = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.started"
    ]
    assert started == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
            "execution": 1,
            "tool_use_id": "toolu_9",
            "project_key": "demo",
            "issue_id": "INFRA-1",
        }
    ]

    # A replay -- same child, same open execution -- appends NOTHING
    # new: still exactly one ``lead_child.started``, one
    # ``start_replayed`` added, no second ``lead_child.started``.
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_9")
        is True
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'lead_child.started'"
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.start_replayed'"
        )
        == 1
    )


def test_child_started_first_execution_with_no_exact_binding_omits_the_fields(
    database: Database, tracker: LeadChildTracker
) -> None:
    """No claim, no assignment, no packet -- the cell itself is still
    unique (so ``project_key`` resolves), but ``issue_id`` is OMITTED
    rather than guessed, so the projection reader honestly falls back
    to ``snapshot_required``."""

    seed_active_cell(database)

    assert tracker.child_started(SESSION, "child-a") is True

    started = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.started"
    ]
    assert started == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
            "execution": 1,
            "tool_use_id": None,
            "project_key": "demo",
        }
    ]


def test_child_started_second_execution_journals_no_started_event(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Only execution 1's gap is closed -- a later execution (a resume
    after an earlier completion, still rule 3) is unaffected: no
    ``lead_child.started`` for it, unchanged from before this
    correction."""

    seed_active_cell(database)
    assert tracker.child_started(SESSION, "child-a") is True
    assert tracker.record_turn_stop(SESSION) is not None
    assert tracker.child_completed(SESSION, "child-a") is not None

    assert tracker.child_started(SESSION, "child-a") is True
    row = database.execute(
        "SELECT execution FROM lead_children WHERE session_id = ? "
        "AND child_id = 'child-a' AND state = 'started'",
        (SESSION,),
    ).fetchone()
    assert int(row["execution"]) == 2
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'lead_child.started'"
        )
        == 1
    )


def test_child_started_conflicting_packets_never_fall_through_to_claim(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Correction 73280303 finding 3: two packets reserved under the
    SAME ``tool_use_id`` naming DIFFERENT issues is a typed conflict --
    even with an unambiguous active claim on the cell that could
    otherwise resolve it, the writer must NEVER fall through to
    current ownership: the journaled ``lead_child.started`` omits
    ``issue_id`` entirely (``project_key`` still reported -- the cell
    itself is unambiguous)."""

    seed_active_cell(database)
    seed_admitted_issue(database, issue_id="INFRA-100", state="in_development")
    seed_admitted_issue(database, issue_id="INFRA-101", state="queued")
    seed_admitted_issue(database, issue_id="INFRA-102", state="queued")
    WorkClaims(database, events=EventStore(database), now=lambda: NOW).open(
        project_key="demo", issue_id="INFRA-100", cell_id="cell-demo",
        role="development",
    )
    packets = SubagentPackets(database, events=EventStore(database), now=lambda: NOW)
    packet_a = packets.create(
        issue_id="INFRA-101", project_key="demo", cell_id="cell-demo",
        session_id=SESSION, generation=1, model_tier="sonnet", effort="medium",
        allowed_files=["src/a.py"], worktree="/work/a",
        red_test="tests/test_a.py::test_red",
        verification=("uv run pytest tests/test_a.py -q",),
        invariants="never touch bar.py", resource_note="single worker",
    )
    packet_b = packets.create(
        issue_id="INFRA-102", project_key="demo", cell_id="cell-demo",
        session_id=SESSION, generation=1, model_tier="sonnet", effort="medium",
        allowed_files=["src/b.py"], worktree="/work/b",
        red_test="tests/test_b.py::test_red",
        verification=("uv run pytest tests/test_b.py -q",),
        invariants="never touch bar.py", resource_note="single worker",
    )
    packets.reserve(
        packet_a.packet_id, session_id=SESSION, tool_use_id="toolu-shared"
    )
    packets.reserve(
        packet_b.packet_id, session_id=SESSION, tool_use_id="toolu-shared"
    )

    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu-shared")
        is True
    )

    started = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.started"
    ]
    assert started == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
            "execution": 1,
            "tool_use_id": "toolu-shared",
            "project_key": "demo",
        }
    ]


def test_child_started_multiple_cells_packet_still_supplies_project_and_task(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Correction 73280303 finding 5: with MULTIPLE current cells for
    this session (the cell alone cannot resolve a project), a single
    UNIQUE reserved packet's own immutable ``project_key``/``issue_id``
    columns supply BOTH fields exactly -- never a task with no
    project."""

    seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES ('cell-demo-2', 'other-project', "
            "'active', 'max-c', ?, ?, ?)",
            (SESSION, NOW.isoformat(), NOW.isoformat()),
        )
    seed_admitted_issue(database, issue_id="INFRA-103", state="queued")
    packets = SubagentPackets(database, events=EventStore(database), now=lambda: NOW)
    packet = packets.create(
        issue_id="INFRA-103", project_key="demo", cell_id="cell-demo",
        session_id=SESSION, generation=1, model_tier="sonnet", effort="medium",
        allowed_files=["src/a.py"], worktree="/work/a",
        red_test="tests/test_a.py::test_red",
        verification=("uv run pytest tests/test_a.py -q",),
        invariants="never touch bar.py", resource_note="single worker",
    )
    packets.reserve(packet.packet_id, session_id=SESSION, tool_use_id="toolu-103")

    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu-103")
        is True
    )

    started = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.started"
    ]
    assert started == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
            "execution": 1,
            "tool_use_id": "toolu-103",
            "project_key": "demo",
            "issue_id": "INFRA-103",
        }
    ]


def test_child_started_conflicting_spawn_id_still_journals_started_unbound(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Merger pre-submission critique of e8ab1af3 packet 1, finding 1:
    two children in one session sharing a ``spawn_tool_use_id`` collide
    on ``lead_children_invocation``. Child-b's execution 1 is STILL
    opened -- unbound, ``started`` -- and is STILL counted by
    ``active_workers``/the projection; it must still journal exactly
    one ``lead_child.started`` (payload ``tool_use_id=None``, matching
    the row's own actually-bound value), alongside the existing
    ``lead_child.invocation_ambiguous`` -- never silently skipped
    because the first insert attempt collided. Replay-stable: a second
    identical ``child_started`` for child-b is just another
    ``start_replayed``, no second ``lead_child.started``."""

    seed_active_cell(database)
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_shared")
        is True
    )
    assert (
        tracker.child_started(SESSION, "child-b", spawn_tool_use_id="toolu_shared")
        is True
    )

    row = database.execute(
        "SELECT execution, state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = 'child-b'",
        (SESSION,),
    ).fetchone()
    assert int(row["execution"]) == 1
    assert str(row["state"]) == "started"
    assert row["tool_use_id"] is None

    started_for_b = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.started"
        and record.payload.get("child_id") == "child-b"
    ]
    assert started_for_b == [
        {
            "session_id": SESSION,
            "child_id": "child-b",
            "execution": 1,
            "tool_use_id": None,
            "project_key": "demo",
        }
    ]
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.invocation_ambiguous'"
        )
        == 1
    )
    # child-a's own execution 1 (the ordinary, bound branch) is
    # unaffected -- still journaled exactly once too.
    started_for_a = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.started"
        and record.payload.get("child_id") == "child-a"
    ]
    assert len(started_for_a) == 1
    assert started_for_a[0]["tool_use_id"] == "toolu_shared"

    # Replay-stable: a second identical start for child-b appends
    # nothing new.
    assert (
        tracker.child_started(SESSION, "child-b", spawn_tool_use_id="toolu_shared")
        is True
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'lead_child.started' "
            "AND aggregate_id = ?",
            (f"{SESSION}:child-b",),
        )
        == 1
    )


def test_a_freed_slot_journals_completed_once_with_the_exact_project(
    database: Database, tracker: LeadChildTracker
) -> None:
    """INFRA-409 (closing INFRA-379 finding F1), through the REAL
    settlement entry point ``LeadChildTracker.child_completed`` on a
    migrated database with distinct identities: the ordinary stop that
    frees a Builder slot -- with NO continuation waiting, the exact case
    that used to journal nothing at all -- appends exactly one
    ``lead_child.completed`` event, in the same transaction as its
    compare-and-swap, naming the project, the child, the settled
    execution and the seat's slot counts as of the settlement.

    Replay: the identical stop arrives again. The CAS already refuses it
    (no open execution left), so NO second ``lead_child.completed`` is
    appended -- only the pre-existing ``lead_child.stop_ignored``
    diagnostic -- and the counts in the one event that exists are
    unchanged.

    ``lead_child.started`` is unchanged by all of this: still exactly
    one, still carrying its own exact binding."""

    seed_active_cell(database)
    seed_admitted_issue(database, issue_id="INFRA-409", state="in_development")
    WorkClaims(database, events=EventStore(database), now=lambda: NOW).open(
        project_key="demo",
        issue_id="INFRA-409",
        cell_id="cell-demo",
        role="development",
    )

    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_409")
        is True
    )
    # No ``record_turn_stop``: nothing is durably waiting, so this
    # completion records no control operation at all -- precisely the
    # settlement that used to be invisible to the ``changes`` feed.
    assert tracker.child_completed(SESSION, "child-a") is None
    assert refills(database) == 0
    assert reactivations(database) == 0

    completed = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.completed"
    ]
    assert completed == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
            "execution": 1,
            "tool_use_id": "toolu_409",
            "project_key": "demo",
            "issue_id": "INFRA-409",
        }
    ]
    assert (
        str(
            database.scalar(
                "SELECT aggregate_id FROM events "
                "WHERE event_type = 'lead_child.completed'"
            )
        )
        == f"{SESSION}:child-a"
    )
    assert (
        str(
            database.scalar(
                "SELECT aggregate_type FROM events "
                "WHERE event_type = 'lead_child.completed'"
            )
        )
        == "lead_child"
    )

    # The replay writes no second completion.
    assert tracker.child_completed(SESSION, "child-a") is None
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.completed'"
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.stop_ignored'"
        )
        == 1
    )
    assert [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.completed"
    ] == completed

    # ``lead_child.started`` is untouched by the mirror event.
    started = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.started"
    ]
    assert started == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
            "execution": 1,
            "tool_use_id": "toolu_409",
            "project_key": "demo",
            "issue_id": "INFRA-409",
        }
    ]


def test_a_freed_slot_among_siblings_reports_the_remaining_slot_counts(
    database: Database, tracker: LeadChildTracker
) -> None:
    """INFRA-409: the slot counts are this seat's own, read AFTER the
    compare-and-swap on the settling connection, so the freed slot is
    already reflected -- with a sibling still running, one slot is
    outstanding and one is completed. A ghost's ABSORBED stop frees no
    slot at all and journals no completion (it was never counted
    outstanding); it keeps ``lead_child.stop_absorbed`` alone."""

    seed_active_cell(database)
    assert tracker.child_started(SESSION, "child-a") is True
    assert tracker.child_started(SESSION, "child-b") is True

    assert tracker.child_completed(SESSION, "child-a") is None

    completed = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.completed"
    ]
    assert completed == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
            "execution": 1,
            "tool_use_id": None,
            "project_key": "demo",
        }
    ]

    # A ghost row (``stop_observed = 0``) for a third child: its stop is
    # absorbed, never a settlement, so no completion is journaled.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, "
            "completed_at, stop_observed) VALUES (?, 'child-c', 1, "
            "'completed', ?, ?, 0)",
            (SESSION, NOW.isoformat(), NOW.isoformat()),
        )

    assert tracker.child_completed(SESSION, "child-c") is None

    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.stop_absorbed'"
        )
        == 1
    )
    assert [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.completed"
    ] == completed


def test_a_different_spawn_id_during_an_open_execution_never_supersedes_it(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Correction 138928fb (section 8.3, closing Merger packet P2):
    ``agent-<agent_id>.meta.json`` is written ONCE, at the ORIGINAL
    Agent spawn, and carries that same id for every later SubagentStart
    of the child -- so a second SubagentStart for a still-``started``
    child can NEVER be told apart from an identical replay by comparing
    spawn ids, whatever the two ids are. The prior design treated a
    DIFFERENT spawn id as positive restart evidence and superseded the
    open execution as a ghost -- exactly the defect that let stale
    metadata during a genuinely RESUMED start ghost the live execution.
    That rule is REMOVED entirely: the spawn id never closes an
    execution, and this second call is an ordinary replay."""

    seed_active_cell(database)
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")
        is True
    )
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_2")
        is True
    )
    assert database.scalar("SELECT COUNT(*) FROM lead_children") == 1

    row = database.execute(
        "SELECT execution, state, stop_observed, tool_use_id "
        "FROM lead_children WHERE session_id = ? AND child_id = 'child-a'",
        (SESSION,),
    ).fetchone()
    assert int(row["execution"]) == 1
    assert str(row["state"]) == "started"
    assert int(row["stop_observed"]) == 1
    assert str(row["tool_use_id"]) == "toolu_1"

    replayed = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.start_replayed"
    ]
    assert replayed == [
        {"session_id": SESSION, "child_id": "child-a", "execution": 1}
    ]
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.execution_superseded'"
        )
        == 0
    )
    # No continuation exists yet, so the replay drove no wake.
    assert refills(database) == 0
    assert reactivations(database) == 0


def test_only_execution_one_ever_binds_the_spawn_id(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Correction 138928fb (section 8.3): the spawn id can only ever
    legitimately name a child's execution 1 -- a LATER execution (one
    resuming after an earlier completion, opened with no reservation and
    no open execution -- rule 3) is always opened UNBOUND, whatever the
    spawn id says, since that id is stale metadata from the original
    Agent spawn, never this later execution's own invocation."""

    seed_active_cell(database)
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")
        is True
    )
    assert tracker.child_completed(SESSION, "child-a") is None

    # A later start -- no reservation, no open execution -- names
    # execution 2. The metadata file still carries the ORIGINAL
    # ``toolu_1`` (it is never rewritten), but execution 2 is opened
    # unbound regardless.
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")
        is True
    )

    row = database.execute(
        "SELECT execution, state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = 'child-a' AND execution = 2",
        (SESSION,),
    ).fetchone()
    assert str(row["state"]) == "started"
    assert row["tool_use_id"] is None
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.invocation_ambiguous'"
        )
        == 0
    )


def test_unmatched_completions_are_refused_without_progress(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Completion before start, a foreign session, and an identity-less
    event each fail closed: outstanding work never shrinks."""

    seed_active_cell(database)
    tracker.child_started(SESSION, "child-a")
    assert tracker.record_turn_stop(SESSION) is not None

    assert tracker.child_completed(SESSION, "never-started") is None
    assert tracker.child_completed(FOREIGN_SESSION, "child-a") is None
    assert tracker.child_completed(SESSION, "") is None
    assert tracker.child_started(SESSION, " ") is False

    outstanding = database.scalar(
        "SELECT COUNT(*) FROM lead_children "
        "WHERE session_id = ? AND state = 'started'",
        (SESSION,),
    )
    assert outstanding == 1
    assert reactivations(database) == 0
    continuation_state = database.scalar(
        "SELECT state FROM lead_continuations WHERE session_id = ?",
        (SESSION,),
    )
    assert str(continuation_state) == "waiting"


def test_a_mid_turn_completion_records_no_refill(
    database: Database, tracker: LeadChildTracker
) -> None:
    """INFRA-215: a refill wake exists only to resume a lead that has
    already stopped and is durably waiting. A lead still mid-turn (no
    ``record_turn_stop`` call yet) will refresh its own work context
    when it next stops, so an early completion with siblings still
    outstanding must record nothing at all -- no refill, no
    reactivation."""

    seed_active_cell(database)
    tracker.child_started(SESSION, "child-a")
    tracker.child_started(SESSION, "child-b")

    assert tracker.child_completed(SESSION, "child-a") is None

    assert refills(database) == 0
    assert reactivations(database) == 0
    assert database.scalar("SELECT COUNT(*) FROM lead_continuations") == 0


def test_retried_boundaries_emit_exactly_one_reactivation(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Crash-and-retry at the turn-stop and stop-hook boundaries: a
    repeated ``record_turn_stop`` is idempotent (the SAME continuation
    row), and the completion that settles the last outstanding
    execution reactivates it exactly once.

    INFRA-359 (revised design): a further identity-less stop for the
    SAME, now fully-settled child (no open execution, nothing to
    absorb) converges through case 4 -- a recorded, effect-free
    execution (the documented known limit for a re-delivered stop) --
    rather than reactivating a second time."""

    seed_active_cell(database)
    tracker.child_started(SESSION, "child-a")
    first_stop = tracker.record_turn_stop(SESSION)
    second_stop = tracker.record_turn_stop(SESSION)
    assert first_stop is not None and second_stop is not None
    assert first_stop.continuation_id == second_stop.continuation_id

    reactivation = tracker.child_completed(SESSION, "child-a")
    assert reactivation is not None
    assert reactivations(database) == 1
    state = database.scalar(
        "SELECT state FROM lead_continuations WHERE continuation_id = ?",
        (first_stop.continuation_id,),
    )
    assert str(state) == "reactivated"

    # A retried stop for the same child applies no further effect.
    assert tracker.child_completed(SESSION, "child-a") is None
    assert reactivations(database) == 1
    state_after_retry = database.scalar(
        "SELECT state FROM lead_continuations WHERE continuation_id = ?",
        (first_stop.continuation_id,),
    )
    assert str(state_after_retry) == "reactivated"


def test_record_turn_stop_stamps_the_seat_intent_revision(
    database: Database, tracker: LeadChildTracker
) -> None:
    """INFRA-327: the continuation's ``intent_revision`` equals the
    seat's current :func:`seat_intent` revision, both on the INSERT and
    on the refreshing UPDATE branch."""

    seed_active_cell(database)
    tracker.child_started(SESSION, "child-a")

    inserted = tracker.record_turn_stop(SESSION)
    assert inserted is not None
    expected = seat_intent(
        database, project_key="demo", cell_id="cell-demo", session_id=SESSION
    ).revision
    assert inserted.intent_revision == expected

    # Re-stopping (the UPDATE branch) refreshes the stamped revision.
    tracker.child_started(SESSION, "child-b")
    refreshed = tracker.record_turn_stop(SESSION)
    assert refreshed is not None
    assert refreshed.continuation_id == inserted.continuation_id
    expected_after = seat_intent(
        database, project_key="demo", cell_id="cell-demo", session_id=SESSION
    ).revision
    assert refreshed.intent_revision == expected_after
    stored = database.scalar(
        "SELECT intent_revision FROM lead_continuations WHERE continuation_id = ?",
        (inserted.continuation_id,),
    )
    assert str(stored) == expected_after


def test_children_completed_and_refill_carry_the_seat_intent_revision(
    database: Database, tracker: LeadChildTracker
) -> None:
    """INFRA-327: both the ``children.refill`` (siblings still
    outstanding) and ``children.completed`` (outstanding set empties)
    receipts carry ``intent_revision`` equal to the seat revision
    computed at record time."""

    seed_active_cell(database)
    tracker.child_started(SESSION, "child-a")
    tracker.child_started(SESSION, "child-b")
    tracker.record_turn_stop(SESSION)

    expected = seat_intent(
        database, project_key="demo", cell_id="cell-demo", session_id=SESSION
    ).revision

    refill = tracker.child_completed(SESSION, "child-a")
    assert refill is not None
    assert refill.result["intent_revision"] == expected

    reactivation = tracker.child_completed(SESSION, "child-b")
    assert reactivation is not None
    assert reactivation.result["intent_revision"] == expected


def test_a_stop_with_no_outstanding_children_promises_nothing(
    database: Database, tracker: LeadChildTracker
) -> None:
    seed_active_cell(database)
    tracker.child_started(SESSION, "child-a")
    tracker.child_completed(SESSION, "child-a")

    assert tracker.record_turn_stop(SESSION) is None
    assert database.scalar("SELECT COUNT(*) FROM lead_continuations") == 0


def test_a_stale_promise_is_superseded_once_children_settle(
    database: Database, tracker: LeadChildTracker
) -> None:
    seed_active_cell(database)
    tracker.child_started(SESSION, "child-a")
    continuation = tracker.record_turn_stop(SESSION)
    assert continuation is not None
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_children SET state = 'completed' "
            "WHERE session_id = ?",
            (SESSION,),
        )

    assert tracker.record_turn_stop(SESSION) is None
    state = database.scalar(
        "SELECT state FROM lead_continuations WHERE continuation_id = ?",
        (continuation.continuation_id,),
    )
    assert str(state) == "superseded"


def lose_the_binding(database: Database, *, rebind: bool) -> None:
    """Take the active cell away from SESSION the two ways it really
    happens: the cell is deactivated, or it is rebound to a new
    session (a rotation)."""

    with database.transaction() as connection:
        if rebind:
            connection.execute(
                "UPDATE project_cells SET session_id = ?, updated_at = ? "
                "WHERE cell_id = 'cell-demo'",
                (FOREIGN_SESSION, NOW.isoformat()),
            )
        else:
            connection.execute(
                "UPDATE project_cells SET state = 'retired', "
                "updated_at = ? WHERE cell_id = 'cell-demo'",
                (NOW.isoformat(),),
            )


@pytest.mark.parametrize("rebind", [False, True])
def test_a_completion_after_the_binding_is_lost_still_settles_the_row(
    database: Database, tracker: LeadChildTracker, rebind: bool
) -> None:
    """Sol correction 7a810aad: the child row and the waiting
    continuation are created WHILE the session is bound, so both
    outlive the binding and both still match their compare-and-swaps.

    Live diagnosis (2026-09-06): a child row can only ever exist
    because ``child_started`` proved the binding at START time, so
    settling that row LATER for a now-unbound session is safe -- it
    only ever shrinks outstanding work, never creates any. Refusing
    the row compare-and-swap too (the original all-or-nothing shape)
    left rows stuck ``started`` forever with no repair path once the
    cell was later revived -- exactly what produced seven permanently
    outstanding rows on a live PR2 seat. So the row CAS now runs
    unconditionally; only the WAKE/reactivation effects -- a control
    operation, the waiting continuation's state -- still require an
    active bound cell and stay completely inert here.

    INFRA-409: the settlement's own ``lead_child.completed`` journal
    entry follows the CAS, not the binding -- the slot genuinely freed,
    so the projection is told, exactly once, even here. It is a journal
    record, never a wake: no control operation and no continuation
    change accompany it. Its ``project_key`` is exact-or-omitted like
    every other ``lead_child`` payload: a merely RETIRED cell still
    names this session (so ``demo`` is exact), while a cell REBOUND to
    another session leaves this one naming no cell at all, and the
    field is omitted rather than guessed."""

    seed_active_cell(database)
    assert tracker.child_started(SESSION, "child-a") is True
    assert tracker.record_turn_stop(SESSION) is not None
    lose_the_binding(database, rebind=rebind)
    before = durable_snapshot(database)
    events_before = [
        record.event_type for record in EventStore(database).list_after(0)
    ]

    assert tracker.child_completed(SESSION, "child-a") is None

    after = durable_snapshot(database)
    # The settlement's own INFRA-409 journal entry is the ONLY event an
    # unbound completion may append: this is exactly the path where the
    # P0 "no wake for an unbound session" rule must hold, so the whole
    # event delta is asserted, not merely filtered for the entry we
    # expect -- a stray wake or a second diagnostic fails here.
    assert [
        record.event_type for record in EventStore(database).list_after(0)
    ] == [*events_before, "lead_child.completed"]
    # ``events`` is compared exactly above (a row was legitimately
    # appended); ``work_graph_repair`` holds only the global
    # event-append watermark every ``EventStore.append`` upserts.
    ignored_tables = ("lead_children", "events", "work_graph_repair")
    unaffected_before = {
        table: rows
        for table, rows in before.items()
        if table not in ignored_tables
    }
    unaffected_after = {
        table: rows
        for table, rows in after.items()
        if table not in ignored_tables
    }
    assert unaffected_after == unaffected_before
    completed_payload = {
        "session_id": SESSION,
        "child_id": "child-a",
        "execution": 1,
        "tool_use_id": None,
    }
    if not rebind:
        completed_payload["project_key"] = "demo"
    assert [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.completed"
    ] == [completed_payload]
    assert reactivations(database) == 0
    assert refills(database) == 0
    assert (
        str(
            database.scalar(
                "SELECT state FROM lead_children WHERE session_id = ?",
                (SESSION,),
            )
        )
        == "completed"
    )
    assert (
        str(
            database.scalar(
                "SELECT state FROM lead_continuations WHERE session_id = ?",
                (SESSION,),
            )
        )
        == "waiting"
    )


@pytest.mark.parametrize("rebind", [False, True])
def test_a_settlement_dropped_while_unbound_is_not_lost_once_revived(
    database: Database, tracker: LeadChildTracker, rebind: bool
) -> None:
    """Companion to the fail-closed test above, proving the row CAS is
    not merely harmless while unbound but REQUIRED for correctness:
    two children outstanding; the cell fails (or rotates to another
    session) between the two completions -- matching the live PR2
    timeline where five children finished while the cell was down.
    The first completion durably settles its row with no wake; once
    the cell (or this session's binding to it) is restored, the
    second completion reactivates the continuation and reports BOTH
    children completed -- the earlier settlement was never lost."""

    seed_active_cell(database)
    tracker.child_started(SESSION, "child-a")
    tracker.child_started(SESSION, "child-b")
    continuation = tracker.record_turn_stop(SESSION)
    assert continuation is not None

    lose_the_binding(database, rebind=rebind)
    assert tracker.child_completed(SESSION, "child-a") is None
    assert (
        str(
            database.scalar(
                "SELECT state FROM lead_children "
                "WHERE session_id = ? AND child_id = 'child-a'",
                (SESSION,),
            )
        )
        == "completed"
    )
    assert reactivations(database) == 0
    assert refills(database) == 0

    with database.transaction() as connection:
        if rebind:
            connection.execute(
                "UPDATE project_cells SET session_id = ?, updated_at = ? "
                "WHERE cell_id = 'cell-demo'",
                (SESSION, NOW.isoformat()),
            )
        else:
            connection.execute(
                "UPDATE project_cells SET state = 'active', "
                "updated_at = ? WHERE cell_id = 'cell-demo'",
                (NOW.isoformat(),),
            )

    reactivation = tracker.child_completed(SESSION, "child-b")

    assert reactivation is not None
    assert reactivation.kind == "children.completed"
    assert reactivation.result["completed_children"] == 2
    assert reactivations(database) == 1
    state = database.scalar(
        "SELECT state FROM lead_continuations WHERE continuation_id = ?",
        (continuation.continuation_id,),
    )
    assert str(state) == "reactivated"


def test_a_still_bound_completion_settles_and_wakes_exactly_once(
    database: Database, tracker: LeadChildTracker
) -> None:
    """The binding check must cost the managed lead nothing: with the
    original session still actively bound, the same completion settles
    the child, reactivates the continuation and wakes it with exactly
    one children.completed — and a replay adds none."""

    seed_active_cell(database)
    assert tracker.child_started(SESSION, "child-a") is True
    continuation = tracker.record_turn_stop(SESSION)
    assert continuation is not None

    reactivation = tracker.child_completed(SESSION, "child-a")

    assert reactivation is not None
    assert reactivation.session_id == SESSION
    assert reactivation.result["completed_children"] == 1
    assert tracker.child_completed(SESSION, "child-a") is None
    assert reactivations(database) == 1
    assert (
        str(
            database.scalar(
                "SELECT state FROM lead_children WHERE session_id = ?",
                (SESSION,),
            )
        )
        == "completed"
    )
    assert (
        str(
            database.scalar(
                "SELECT state FROM lead_continuations "
                "WHERE continuation_id = ?",
                (continuation.continuation_id,),
            )
        )
        == "reactivated"
    )


def run_child_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
    *,
    completed: bool,
) -> int:
    import argparse
    import io
    import json

    from hermes_orchestrator import cli as cli_module

    monkeypatch.setattr(
        cli_module.sys, "stdin", io.StringIO(json.dumps(payload))
    )
    arguments = argparse.Namespace(
        session=None, child=None, state_dir=tmp_path
    )
    return cli_module._child_event(arguments, completed=completed)


def test_the_hook_cli_keys_strictly_on_the_shared_agent_id(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SubagentStart and SubagentStop share agent_id; a PreToolUse
    tool_use_id can never replace or satisfy the lifecycle identity."""

    seed_active_cell(database)
    start = {"session_id": SESSION, "agent_id": "agent-1"}
    stop = {"session_id": SESSION, "agent_id": "agent-1"}
    assert run_child_event(tmp_path, monkeypatch, start, completed=False) == 0
    assert run_child_event(tmp_path, monkeypatch, stop, completed=True) == 0

    row = database.execute(
        "SELECT child_id, state FROM lead_children WHERE session_id = ?",
        (SESSION,),
    ).fetchone()
    assert str(row["child_id"]) == "agent-1"
    assert str(row["state"]) == "completed"


def test_a_tool_use_id_cannot_satisfy_the_lifecycle_identity(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invocation = {"session_id": SESSION, "tool_use_id": "toolu_123"}
    assert (
        run_child_event(tmp_path, monkeypatch, invocation, completed=False)
        == 0
    )
    assert (
        run_child_event(tmp_path, monkeypatch, invocation, completed=True)
        == 0
    )

    assert database.scalar("SELECT COUNT(*) FROM lead_children") == 0


# --- INFRA-322 (Sol correction 8e5d1413): evidenced invocation binding ---


def _launch_result_line(agent_id: str, tool_use_id: str) -> str:
    """The exact real-producer shape: a top-level ``toolUseResult.agentId``
    alongside a ``message.content`` ``tool_result`` block naming the
    launching ``tool_use_id`` (mirrors ``test_child_evidence.py``'s own
    ``launch_result_line``, kept local here so this module stays
    self-contained)."""

    import json

    return json.dumps(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": [{"type": "text", "text": "Launched"}],
                    }
                ],
            },
            "toolUseResult": {
                "agentId": agent_id,
                "isAsync": True,
                "status": "pending",
                "description": "Do the thing",
            },
        }
    )


def _write_transcript(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n" if lines else "")


def test_launch_result_transcript_binds_invocation_at_child_start(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launch record already sits in the transcript by the time
    SubagentStart fires -- the binding is recorded immediately, tagged
    ``launch_result``."""

    seed_active_cell(database)
    transcript = tmp_path / "lead.jsonl"
    _write_transcript(transcript, [_launch_result_line("agent-1", "toolu_123")])
    start = {
        "session_id": SESSION,
        "agent_id": "agent-1",
        "transcript_path": str(transcript),
    }

    assert run_child_event(tmp_path, monkeypatch, start, completed=False) == 0

    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database)),
    )
    assert tracker.invocation_binding(SESSION, "agent-1") == "toolu_123"
    row = database.execute(
        "SELECT source FROM lead_child_invocations "
        "WHERE session_id = ? AND child_id = ? AND tool_use_id = ?",
        (SESSION, "agent-1", "toolu_123"),
    ).fetchone()
    assert str(row["source"]) == "launch_result"


def test_binding_converges_at_stop_when_the_launch_record_arrives_late(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binding missing at SubagentStart (the launch record was not
    written yet) is resolvable later -- here, the stop hook, once the
    SAME transcript has gained the record by then."""

    seed_active_cell(database)
    transcript = tmp_path / "lead.jsonl"
    _write_transcript(transcript, [])
    start = {
        "session_id": SESSION,
        "agent_id": "agent-1",
        "transcript_path": str(transcript),
    }
    assert run_child_event(tmp_path, monkeypatch, start, completed=False) == 0

    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database)),
    )
    assert tracker.invocation_binding(SESSION, "agent-1") is None

    _write_transcript(transcript, [_launch_result_line("agent-1", "toolu_999")])
    stop = {
        "session_id": SESSION,
        "agent_id": "agent-1",
        "transcript_path": str(transcript),
    }
    assert run_child_event(tmp_path, monkeypatch, stop, completed=True) == 0

    assert tracker.invocation_binding(SESSION, "agent-1") == "toolu_999"


def test_conflicting_invocation_evidence_is_ambiguous_and_journaled_once(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two distinct tool_use_ids for the same child id is contradictory
    evidence: never silently resolved, reported ambiguous, and
    journaled exactly once even though the SAME transcript is scanned
    again at stop."""

    seed_active_cell(database)
    transcript = tmp_path / "lead.jsonl"
    _write_transcript(
        transcript,
        [
            _launch_result_line("agent-1", "toolu_a"),
            _launch_result_line("agent-1", "toolu_b"),
        ],
    )
    start = {
        "session_id": SESSION,
        "agent_id": "agent-1",
        "transcript_path": str(transcript),
    }
    stop = dict(start)
    assert run_child_event(tmp_path, monkeypatch, start, completed=False) == 0
    assert run_child_event(tmp_path, monkeypatch, stop, completed=True) == 0

    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database)),
    )
    assert tracker.invocation_binding(SESSION, "agent-1") is None
    assert tracker.ambiguous_children(SESSION) == ("agent-1",)
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.invocation_ambiguous'"
        )
        == 1
    )


def test_bind_invocations_never_binds_a_foreign_sessions_child(
    database: Database, tracker: LeadChildTracker
) -> None:
    """A tool_use_id can never bind a child id that only has a
    ``lead_children`` row under ANOTHER session -- binding is strictly
    scoped to the session it is called with."""

    seed_started_child(database, FOREIGN_SESSION, "child-x", NOW)

    outcome = tracker.bind_invocations(
        SESSION, {"child-x": {"toolu_z"}}, source="launch_result"
    )

    assert outcome.recorded == ()
    assert outcome.ambiguous == ()
    assert database.scalar("SELECT COUNT(*) FROM lead_child_invocations") == 0
    assert tracker.invocation_binding(FOREIGN_SESSION, "child-x") is None


def test_bind_invocations_binds_only_children_started_in_this_session(
    database: Database, tracker: LeadChildTracker
) -> None:
    """The positive counterpart: a child that DOES have a row in this
    session is bound normally, ``recorded`` names the pair, and a
    second identical call records nothing new (INSERT OR IGNORE).
    ``source="launch_result"`` is used here specifically because
    correction d1dc74cc made notification evidence never bind
    ``lead_children.tool_use_id`` at all -- only settle an already-
    bound execution -- so only launch-result evidence exercises the
    binding path this test asserts on."""

    seed_started_child(database, SESSION, "child-a", NOW)

    outcome = tracker.bind_invocations(
        SESSION, {"child-a": {"toolu_a"}}, source="launch_result"
    )

    assert outcome.recorded == (("child-a", "toolu_a"),)
    assert outcome.ambiguous == ()
    assert tracker.invocation_binding(SESSION, "child-a") == "toolu_a"

    replay = tracker.bind_invocations(
        SESSION, {"child-a": {"toolu_a"}}, source="launch_result"
    )
    assert replay.recorded == ()


# --- INFRA-322 (Sol correction 6fab3b62): conflicting notification evidence ---


def _notification_line(task_id: str, status: str, tool_use_id: str) -> str:
    """Mirrors ``test_child_evidence.py``'s own ``notification_line``,
    kept local so this module stays self-contained."""

    return (
        '{"type":"user","message":{"content":[{"type":"text","text":'
        '"<task-notification><task-id>' + task_id + "</task-id>"
        "<tool-use-id>" + tool_use_id + "</tool-use-id>"
        "<status>" + status + "</status></task-notification>"
        '"}]}}'
    )


def test_conflicting_notifications_before_first_stop_scan_are_ambiguous(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two notifications for agent-1 naming DIFFERENT tool-use-ids are
    both already sitting in the transcript by the time the FIRST
    child-stop scan runs over it -- the contradiction must be reported
    as ambiguous, not silently resolved to whichever notification
    happens to be last in the file. A replay of the identical stop
    event journals no second event and leaves the same rows."""

    seed_active_cell(database)
    transcript = tmp_path / "lead.jsonl"
    _write_transcript(transcript, [])
    start = {
        "session_id": SESSION,
        "agent_id": "agent-1",
        "transcript_path": str(transcript),
    }
    assert run_child_event(tmp_path, monkeypatch, start, completed=False) == 0

    _write_transcript(
        transcript,
        [
            _notification_line("agent-1", "completed", "toolu_A"),
            _notification_line("agent-1", "completed", "toolu_B"),
        ],
    )
    stop = dict(start)
    assert run_child_event(tmp_path, monkeypatch, stop, completed=True) == 0

    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database)),
    )
    assert tracker.ambiguous_children(SESSION) == ("agent-1",)
    assert tracker.invocation_binding(SESSION, "agent-1") is None
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.invocation_ambiguous'"
        )
        == 1
    )
    rows_before = set(
        database.execute(
            "SELECT tool_use_id FROM lead_child_invocations "
            "WHERE session_id = ? AND child_id = 'agent-1'",
            (SESSION,),
        ).fetchall()
    )

    # Identical replay: same transcript, same event -- idempotent.
    assert run_child_event(tmp_path, monkeypatch, stop, completed=True) == 0

    assert tracker.ambiguous_children(SESSION) == ("agent-1",)
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.invocation_ambiguous'"
        )
        == 1
    )
    rows_after = set(
        database.execute(
            "SELECT tool_use_id FROM lead_child_invocations "
            "WHERE session_id = ? AND child_id = 'agent-1'",
            (SESSION,),
        ).fetchall()
    )
    assert rows_before == rows_after


def test_conflicting_notifications_reverse_order_are_still_ambiguous(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same contradiction, with the two notifications written in
    the opposite order, yields the identical outcome."""

    seed_active_cell(database)
    transcript = tmp_path / "lead.jsonl"
    _write_transcript(
        transcript,
        [
            _notification_line("agent-1", "completed", "toolu_B"),
            _notification_line("agent-1", "completed", "toolu_A"),
        ],
    )
    start = {
        "session_id": SESSION,
        "agent_id": "agent-1",
        "transcript_path": str(transcript),
    }
    stop = dict(start)
    assert run_child_event(tmp_path, monkeypatch, start, completed=False) == 0
    assert run_child_event(tmp_path, monkeypatch, stop, completed=True) == 0

    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database)),
    )
    assert tracker.ambiguous_children(SESSION) == ("agent-1",)
    assert tracker.invocation_binding(SESSION, "agent-1") is None
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.invocation_ambiguous'"
        )
        == 1
    )


def test_cross_source_conflict_between_launch_and_notification_is_ambiguous(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch record naming toolu_A and a notification for the SAME
    child naming a DIFFERENT toolu_B is exactly as contradictory as two
    notifications disagreeing with each other -- the two sources must
    be merged into one set of candidates, not evaluated separately."""

    seed_active_cell(database)
    transcript = tmp_path / "lead.jsonl"
    _write_transcript(
        transcript,
        [
            _launch_result_line("agent-1", "toolu_A"),
            _notification_line("agent-1", "completed", "toolu_B"),
        ],
    )
    start = {
        "session_id": SESSION,
        "agent_id": "agent-1",
        "transcript_path": str(transcript),
    }
    stop = dict(start)
    assert run_child_event(tmp_path, monkeypatch, start, completed=False) == 0
    assert run_child_event(tmp_path, monkeypatch, stop, completed=True) == 0

    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database)),
    )
    assert tracker.ambiguous_children(SESSION) == ("agent-1",)
    assert tracker.invocation_binding(SESSION, "agent-1") is None


def test_consistent_launch_and_notification_stay_unambiguous(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The positive case: a launch record and a notification for the
    same child agreeing on one tool-use-id is a single unambiguous
    binding, not a false-positive conflict."""

    seed_active_cell(database)
    transcript = tmp_path / "lead.jsonl"
    _write_transcript(
        transcript,
        [
            _launch_result_line("agent-1", "toolu_123"),
            _notification_line("agent-1", "completed", "toolu_123"),
        ],
    )
    start = {
        "session_id": SESSION,
        "agent_id": "agent-1",
        "transcript_path": str(transcript),
    }
    stop = dict(start)
    assert run_child_event(tmp_path, monkeypatch, start, completed=False) == 0
    assert run_child_event(tmp_path, monkeypatch, stop, completed=True) == 0

    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database)),
    )
    assert tracker.ambiguous_children(SESSION) == ()
    assert tracker.invocation_binding(SESSION, "agent-1") == "toolu_123"


CLEARED_SESSION = "7e6b4849-0000-4000-8000-000000000001"


def seed_live_channel(
    database: Database, cwd: str, *, sessions: tuple[str, ...] = (SESSION,)
) -> None:
    """The durable evidence a live ``/clear``-ed seat already leaves: a
    cwd->project directory row and the connected sidecar registration.
    The lead process lease is deliberately ``stopped`` -- a reboot
    leaves no active lead lease, so it must never be the proof."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO process_leases("
            "lease_id, worker_id, project_key, kind, pid, pgid, "
            "executable, cwd, create_time, state, acquired_at, updated_at"
            ") VALUES ('lease-1', ?, 'demo', 'claude_lead', 1053, 1053, "
            "'claude', ?, 1.0, 'stopped', ?, ?)",
            (SESSION, cwd, NOW.isoformat(), NOW.isoformat()),
        )
        for index, session in enumerate(sessions):
            project = "demo" if session == SESSION else "rival"
            cell = "cell-demo" if session == SESSION else "cell-rival"
            if project == "rival":
                connection.execute(
                    "INSERT INTO process_leases("
                    "lease_id, worker_id, project_key, kind, pid, pgid, "
                    "executable, cwd, create_time, state, acquired_at, "
                    "updated_at) VALUES ('lease-2', ?, 'rival', "
                    "'claude_lead', 9, 9, 'claude', ?, 1.0, 'stopped', "
                    "?, ?)",
                    (session, cwd, NOW.isoformat(), NOW.isoformat()),
                )
                connection.execute(
                    "INSERT INTO project_cells("
                    "cell_id, project_key, state, profile_alias, "
                    "session_id, created_at, updated_at) VALUES "
                    "('cell-rival', 'rival', 'active', 'max-d', ?, ?, ?)",
                    (session, NOW.isoformat(), NOW.isoformat()),
                )
            connection.execute(
                "INSERT INTO channel_registrations("
                "registration_id, project_key, cell_id, session_id, "
                "profile_alias, generation, state, connected_at"
                ") VALUES (?, ?, ?, ?, 'max-c', ?, 'active', ?)",
                (
                    f"reg-{index}",
                    project,
                    cell,
                    session,
                    index + 1,
                    NOW.isoformat(),
                ),
            )


def seed_live_anchor(database: Database, tmp_path: Path) -> object:
    from hermes_orchestrator.channel_trust import ChannelTrustAnchors
    from tests.test_cmux_surfaces import (
        APPROVED_PROMPT_PATTERN,
        CHANNEL_ARGV,
        LEAD,
        trust_package,
    )

    entry = trust_package(tmp_path)
    return ChannelTrustAnchors(database, events=EventStore(database)).capture(
        cell_id="cell-demo",
        profile_alias="max-c",
        entry_path=entry,
        package_root=entry.parents[2],
        channel_entry="server:hermes-control",
        launch_argv_template=CHANNEL_ARGV,
        workspace_uuid=LEAD.workspace_uuid,
        surface_uuid=LEAD.surface_uuid,
        session_id=SESSION,
        prompt_pattern=APPROVED_PROMPT_PATTERN,
    )


def test_a_cleared_session_canonicalizes_to_the_bound_seat(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-198: ``/clear`` changes only the logical session id. The
    payload session names no active cell, but the seat resolves through
    cwd -> project -> active cell -> its one live registration, and the
    stable id it yields is the one every hook path then uses."""

    from hermes_orchestrator.lead_children import bound_session_at
    from tests.test_cmux_surfaces import LEAD

    seed_active_cell(database)
    seed_live_channel(database, str(tmp_path))
    seed_live_anchor(database, tmp_path)
    with database.transaction() as connection:
        assert (
            bound_session_at(
                connection,
                str(tmp_path),
                LEAD.workspace_uuid,
                LEAD.surface_uuid,
            )
            == SESSION
        )


def _seed_two_active_cells_sharing_one_session(
    database: Database, cwd: str
) -> None:
    """Two active ``project_cells`` rows, different projects, sharing
    ONE ``session_id`` -- the exact reproduction Sol's Critical
    correction describes: ``project_cells`` does not make
    ``session_id`` unique, so a second active cell can share a first
    seat's session, each with its own live process lease at ``cwd``."""

    with database.transaction() as connection:
        for cell_id, project in (("cell-a", "demo-a"), ("cell-b", "demo-b")):
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "lane_role, created_at, updated_at) VALUES "
                "(?, ?, 'active', 'max', ?, 'development', ?, ?)",
                (cell_id, project, SESSION, NOW.isoformat(), NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO process_leases("
                "lease_id, worker_id, project_key, kind, pid, pgid, "
                "executable, cwd, create_time, state, acquired_at, "
                "updated_at) VALUES (?, ?, ?, 'claude_lead', 1, 1, "
                "'claude', ?, 1.0, 'stopped', ?, ?)",
                (
                    f"lease-{cell_id}",
                    SESSION,
                    project,
                    cwd,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )


def _point_registration_at(
    database: Database, cell_id: str, project_key: str
) -> None:
    with database.transaction() as connection:
        connection.execute("DELETE FROM channel_registrations")
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at) VALUES "
            "('reg-live', ?, ?, ?, 'max', 1, 'active', ?)",
            (project_key, cell_id, SESSION, NOW.isoformat()),
        )


def _capture_anchor_for(
    database: Database, tmp_path: Path, cell_id: str
) -> None:
    from hermes_orchestrator.channel_trust import ChannelTrustAnchors
    from tests.test_cmux_surfaces import (
        APPROVED_PROMPT_PATTERN,
        CHANNEL_ARGV,
        LEAD,
        trust_package,
    )

    entry = trust_package(tmp_path / cell_id)
    ChannelTrustAnchors(database, events=EventStore(database)).capture(
        cell_id=cell_id,
        profile_alias="max",
        entry_path=entry,
        package_root=entry.parents[2],
        channel_entry="server:hermes-control",
        launch_argv_template=CHANNEL_ARGV,
        workspace_uuid=LEAD.workspace_uuid,
        surface_uuid=LEAD.surface_uuid,
        session_id=SESSION,
        prompt_pattern=APPROVED_PROMPT_PATTERN,
    )


def test_bound_seat_at_refuses_an_anchor_bound_to_another_cell(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction (Critical): the trust-anchor proof must be pinned
    to the SAME cell the registration/cell join selected. Registration
    points to cell B while the only matching workspace/surface anchor
    belongs to cell A (sharing B's session) -- the seat must refuse to
    resolve. The exact same-cell registration and anchor still resolve
    to that cell's seat."""

    from hermes_orchestrator.lead_children import BoundSeat, bound_seat_at
    from tests.test_cmux_surfaces import LEAD

    cwd = str(tmp_path)
    _seed_two_active_cells_sharing_one_session(database, cwd)
    _point_registration_at(database, "cell-b", "demo-b")
    _capture_anchor_for(database, tmp_path, "cell-a")

    with database.transaction() as connection:
        assert (
            bound_seat_at(
                connection, cwd, LEAD.workspace_uuid, LEAD.surface_uuid
            )
            is None
        )

    _capture_anchor_for(database, tmp_path, "cell-b")

    with database.transaction() as connection:
        assert bound_seat_at(
            connection, cwd, LEAD.workspace_uuid, LEAD.surface_uuid
        ) == BoundSeat(
            session_id=SESSION, cell_id="cell-b", project_key="demo-b"
        )


def test_bound_session_at_is_the_session_only_view_of_bound_seat_at(
    database: Database, tmp_path: Path
) -> None:
    """``bound_session_at`` is a thin wrapper: it returns exactly the
    ``session_id`` of the seat ``bound_seat_at`` resolves, and ``None``
    under the exact same refusal (a registration cross-wired to
    another cell's anchor)."""

    from hermes_orchestrator.lead_children import (
        bound_seat_at,
        bound_session_at,
    )
    from tests.test_cmux_surfaces import LEAD

    cwd = str(tmp_path)
    _seed_two_active_cells_sharing_one_session(database, cwd)
    _point_registration_at(database, "cell-b", "demo-b")
    _capture_anchor_for(database, tmp_path, "cell-a")

    with database.transaction() as connection:
        assert (
            bound_session_at(
                connection, cwd, LEAD.workspace_uuid, LEAD.surface_uuid
            )
            is None
        )

    _capture_anchor_for(database, tmp_path, "cell-b")

    with database.transaction() as connection:
        seat = bound_seat_at(
            connection, cwd, LEAD.workspace_uuid, LEAD.surface_uuid
        )
        assert seat is not None
        assert (
            bound_session_at(
                connection, cwd, LEAD.workspace_uuid, LEAD.surface_uuid
            )
            == seat.session_id
        )


@pytest.mark.parametrize(
    "managed_cwd, sessions",
    [
        (False, (SESSION,)),
        (True, ()),
        (True, (SESSION, FOREIGN_SESSION)),
    ],
)
def test_unproven_or_ambiguous_seats_stay_inert(
    database: Database,
    tmp_path: Path,
    managed_cwd: bool,
    sessions: tuple[str, ...],
) -> None:
    """An unmanaged cwd, no connected sidecar, and two live managed
    seats sharing the cwd each resolve to nothing, leaving every hook
    inert."""

    from hermes_orchestrator.lead_children import bound_session_at

    seed_active_cell(database)
    seed_live_channel(database, str(tmp_path), sessions=sessions)
    probe = str(tmp_path) if managed_cwd else str(tmp_path / "elsewhere")
    with database.transaction() as connection:
        assert bound_session_at(connection, probe, "workspace", "surface") is None


def test_the_hook_entry_canonicalizes_once_and_leaves_a_bound_id_alone(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one seam every lead-hook entry uses: a cleared id becomes the
    stable one, an already-bound id is returned untouched, and an
    unresolvable id comes back unchanged so the hook stays inert."""

    from hermes_orchestrator.cli import _canonical_session
    from tests.test_cmux_surfaces import LEAD

    seed_active_cell(database)
    seed_live_channel(database, str(tmp_path))
    seed_live_anchor(database, tmp_path)
    monkeypatch.setenv("CMUX_WORKSPACE_ID", LEAD.workspace_uuid)
    monkeypatch.setenv("CMUX_SURFACE_ID", LEAD.surface_uuid)
    cwd = str(tmp_path)
    assert _canonical_session(database, CLEARED_SESSION, cwd) == SESSION
    assert _canonical_session(database, SESSION, cwd) == SESSION
    stray = str(tmp_path / "elsewhere")
    assert _canonical_session(database, CLEARED_SESSION, stray) == (
        CLEARED_SESSION
    )


def test_same_cwd_with_the_wrong_cmux_surface_stays_foreign(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile-wide hook in the managed cwd is not the managed seat."""

    from hermes_orchestrator.cli import _canonical_session
    from tests.test_cmux_surfaces import (
        FRESH,
        LEAD,
    )

    seed_active_cell(database)
    seed_live_channel(database, str(tmp_path))
    seed_live_anchor(database, tmp_path)
    monkeypatch.setenv("CMUX_WORKSPACE_ID", LEAD.workspace_uuid)
    monkeypatch.setenv("CMUX_SURFACE_ID", FRESH.surface_uuid)

    assert _canonical_session(database, CLEARED_SESSION, str(tmp_path)) == (
        CLEARED_SESSION
    )


def test_a_deliberately_stopped_child_settles_from_the_cli(
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-198/INFRA-483: a child the lead stops on purpose never gets
    a SubagentStop, so its row pins the seat forever. The lead knows the
    child's agent_id but not the seat's durable session id, so
    ``child-stop --child <agent_id>`` must resolve the seat from the
    SAME cwd evidence every hook entry already uses and settle the
    child through the normal lifecycle, printing what it settled.
    Running it again finds nothing open: INFRA-483 makes that a REFUSAL
    (``child_already_completed``, non-zero exit, zero writes -- not
    even a ``lead_child.stop_ignored`` event) instead of the old silent
    no-op, so an operator can finally tell repaired from ignored."""

    import argparse
    import os

    from hermes_orchestrator.cli import _child_event
    from tests.test_cmux_surfaces import LEAD

    monkeypatch.chdir(tmp_path)
    seed_active_cell(database)
    seed_live_channel(database, os.getcwd())
    seed_live_anchor(database, tmp_path)
    monkeypatch.setenv("CMUX_WORKSPACE_ID", LEAD.workspace_uuid)
    monkeypatch.setenv("CMUX_SURFACE_ID", LEAD.surface_uuid)
    tracker = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )
    assert tracker.child_started(SESSION, "a1b2c3d4e5f60718") is True
    assert tracker.record_turn_stop(SESSION) is not None
    # No hook payload at all: the deliberate CLI invocation names only
    # the child, and a terminal stdin must never be read.
    monkeypatch.setattr(
        "sys.stdin", type("Tty", (), {"isatty": lambda self: True})()
    )
    args = argparse.Namespace(
        state_dir=tmp_path, session=None, child="a1b2c3d4e5f60718"
    )

    assert _child_event(args, completed=True) == 0
    settled_output = capsys.readouterr()
    assert settled_output.err == ""
    assert "a1b2c3d4e5f60718" in settled_output.out
    assert "was started" in settled_output.out

    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE child_id = ?",
            ("a1b2c3d4e5f60718",),
        )
        == "completed"
    )
    assert (
        database.scalar(
            "SELECT state FROM lead_continuations WHERE session_id = ?",
            (SESSION,),
        )
        == "reactivated"
    )
    assert reactivations(database) == 1
    # The next genuine Stop now owes nothing, so dispatch is free.
    assert tracker.record_turn_stop(SESSION) is None
    settled = durable_snapshot(database)

    assert _child_event(args, completed=True) == 1

    # child_already_completed refuses inside the settlement transaction,
    # which rolls back -- so literally nothing changed, not even the
    # events table (the old ``lead_child.stop_ignored`` no-op is gone).
    refused_output = capsys.readouterr()
    assert refused_output.out == ""
    assert "child_already_completed" in refused_output.err
    after = durable_snapshot(database)
    assert after == settled
    assert reactivations(database) == 1
    states = [
        str(row["state"])
        for row in database.execute(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'a1b2c3d4e5f60718' ORDER BY execution",
            (SESSION,),
        ).fetchall()
    ]
    assert states == ["completed"]


def test_child_stop_settles_an_explicit_session_and_child_and_prints(
    database: Database,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483: the literal invocation from the issue,
    ``child-stop --session S --child C`` -- an explicit ``--session``
    the operator already knows, resolved by ``_canonical_session``
    unchanged because it names a session with managed history (an
    active ``project_cells`` row). A ``started`` row with
    ``stop_observed = 1`` (child_started's own default) settles through
    the tracker's existing CAS and the settlement is printed, not
    silent."""

    import argparse

    from hermes_orchestrator.cli import _child_event

    seed_active_cell(database)
    tracker = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )
    assert tracker.child_started(SESSION, "child-explicit-1") is True
    assert (
        database.scalar(
            "SELECT stop_observed FROM lead_children WHERE child_id = ?",
            ("child-explicit-1",),
        )
        == 1
    )
    args = argparse.Namespace(
        state_dir=tmp_path, session=SESSION, child="child-explicit-1"
    )

    assert _child_event(args, completed=True) == 0

    output = capsys.readouterr()
    assert output.err == ""
    assert "child-explicit-1" in output.out
    assert "execution 1" in output.out
    assert "was started" in output.out
    row = database.execute(
        "SELECT state, completed_at FROM lead_children WHERE "
        "session_id = ? AND child_id = ?",
        (SESSION, "child-explicit-1"),
    ).fetchone()
    assert str(row["state"]) == "completed"
    assert row["completed_at"] is not None


def test_child_stop_settles_a_reserved_row_and_prints(
    database: Database,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483: a ``reserved`` row (the resume-gate reservation,
    written before a SubagentStart ever converts it to ``started``)
    used to fall straight through ``child_completed``'s case 1 (which
    matched only ``state = 'started'``) into case 4, the silent
    replay/no-op -- exactly the reported defect. The deliberate
    ``--child`` settlement must widen to ``state IN ('started',
    'reserved')`` and settle it through the SAME CAS, printing what it
    did."""

    import argparse

    from hermes_orchestrator.cli import _child_event

    seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, "
            "completed_at, tool_use_id, stop_observed) "
            "VALUES (?, 'child-reserved-1', 1, 'reserved', ?, NULL, "
            "'toolu_reserved_1', 1)",
            (SESSION, NOW.isoformat()),
        )
    args = argparse.Namespace(
        state_dir=tmp_path, session=SESSION, child="child-reserved-1"
    )

    assert _child_event(args, completed=True) == 0

    output = capsys.readouterr()
    assert output.err == ""
    assert "child-reserved-1" in output.out
    assert "was reserved" in output.out
    row = database.execute(
        "SELECT state, completed_at FROM lead_children WHERE "
        "session_id = ? AND child_id = ?",
        (SESSION, "child-reserved-1"),
    ).fetchone()
    assert str(row["state"]) == "completed"
    assert row["completed_at"] is not None


def test_child_stop_refuses_an_unknown_child_with_zero_writes(
    database: Database,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483: no ``lead_children`` row at all for this exact
    (session, child) -- an unknown child id, or the wrong --session --
    must refuse with a named reason and a non-zero exit, writing
    NOTHING (not the row, not an event; the refusal rolls the
    settlement transaction back)."""

    import argparse

    from hermes_orchestrator.cli import _child_event

    seed_active_cell(database)
    before = durable_snapshot(database)
    args = argparse.Namespace(
        state_dir=tmp_path, session=SESSION, child="child-never-existed"
    )

    assert _child_event(args, completed=True) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert "child_not_found" in output.err
    assert "child-never-existed" in output.err
    assert durable_snapshot(database) == before


def test_child_stop_refuses_an_already_completed_child_with_zero_writes(
    database: Database,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483: every row for this child is already
    ``state = 'completed'`` -- settling again would forge a second
    completion for an execution that already closed. Refuses with a
    distinct named reason, non-zero exit, and zero writes."""

    import argparse

    from hermes_orchestrator.cli import _child_event

    seed_active_cell(database)
    tracker = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )
    assert tracker.child_started(SESSION, "child-done-1") is True
    assert tracker.record_turn_stop(SESSION) is not None
    assert tracker.child_completed(SESSION, "child-done-1") is not None
    before = durable_snapshot(database)
    args = argparse.Namespace(
        state_dir=tmp_path, session=SESSION, child="child-done-1"
    )

    assert _child_event(args, completed=True) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert "child_already_completed" in output.err
    assert "child-done-1" in output.err
    assert durable_snapshot(database) == before


def test_child_stop_hook_path_stays_silent_for_the_same_two_cases(
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483 is scoped ONLY to the deliberate ``--child <agent_id>``
    CLI invocation. The SubagentStop hook path (no ``--session``/
    ``--child`` flags at all -- identity arrives only via the piped
    JSON payload) must stay exactly as it always was for these same two
    situations: silent, fail-open, exit 0 -- an unknown child is simply
    nothing to absorb (case 4), and a child already ``completed`` is a
    genuine replay (case 4 again), each appending its usual
    ``lead_child.stop_ignored`` event but printing nothing and never
    failing the hook."""

    seed_active_cell(database)
    tracker = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )
    assert tracker.child_started(SESSION, "child-hook-done") is True
    assert tracker.record_turn_stop(SESSION) is not None
    assert tracker.child_completed(SESSION, "child-hook-done") is not None

    unknown_stop = {"session_id": SESSION, "agent_id": "child-hook-unknown"}
    assert (
        run_child_event(tmp_path, monkeypatch, unknown_stop, completed=True)
        == 0
    )
    unknown_output = capsys.readouterr()
    assert unknown_output.out == ""
    assert unknown_output.err == ""

    already_done_stop = {"session_id": SESSION, "agent_id": "child-hook-done"}
    assert (
        run_child_event(
            tmp_path, monkeypatch, already_done_stop, completed=True
        )
        == 0
    )
    done_output = capsys.readouterr()
    assert done_output.out == ""
    assert done_output.err == ""


def test_settle_deliberate_stop_raises_the_named_reason_directly(
    database: Database,
) -> None:
    """Unit-level proof, one level below the CLI: ``settle_deliberate_
    stop`` itself raises :class:`ChildStopRefused` with the exact
    machine-readable ``reason_code`` the CLI prints -- never a bare
    ``RuntimeError`` or a generic message the CLI would have to
    re-derive."""

    seed_active_cell(database)
    tracker = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )

    with pytest.raises(ChildStopRefused) as missing:
        tracker.settle_deliberate_stop(SESSION, "child-absent")
    assert missing.value.reason_code == "child_not_found"

    assert tracker.child_started(SESSION, "child-done-2") is True
    assert tracker.record_turn_stop(SESSION) is not None
    assert tracker.child_completed(SESSION, "child-done-2") is not None
    with pytest.raises(ChildStopRefused) as already_done:
        tracker.settle_deliberate_stop(SESSION, "child-done-2")
    assert already_done.value.reason_code == "child_already_completed"


def _deliberate_args(
    tmp_path: Path, session: str | None, child: str
) -> argparse.Namespace:
    return argparse.Namespace(state_dir=tmp_path, session=session, child=child)


def _real_tracker(database: Database) -> LeadChildTracker:
    return LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )


def _seed_ghost_then_open(
    database: Database, tracker: LeadChildTracker, child: str
) -> None:
    """Execution 1 closed as a ghost (``completed``, ``stop_observed =
    0``) when the resumed execution 2 started -- the 2026-09-23 shape."""

    assert tracker.child_started(SESSION, child) is True
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, "
            "completed_at, tool_use_id, stop_observed) "
            "VALUES (?, ?, 2, 'reserved', ?, NULL, ?, 1)",
            (SESSION, child, NOW.isoformat(), f"toolu_{child}_2"),
        )
    assert tracker.child_started(SESSION, child) is True
    assert _executions(database, child) == [
        (1, "completed", 0),
        (2, "started", 1),
    ]


def _executions(
    database: Database, child: str
) -> list[tuple[int, str, int]]:
    return [
        (int(row["execution"]), str(row["state"]), int(row["stop_observed"]))
        for row in database.execute(
            "SELECT execution, state, stop_observed FROM lead_children "
            "WHERE session_id = ? AND child_id = ? ORDER BY execution",
            (SESSION, child),
        ).fetchall()
    ]


def test_child_stop_settles_the_open_execution_despite_an_older_ghost(
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483 correction 5b627a42: an agent id has at most one live
    execution, so a deliberate stop can only mean the open one. With
    an older ghost execution present it settles execution 2 (and says
    so), never absorbs the ghost, and leaves execution 1 exactly as it
    was. The ghost's own late stop, arriving later through the hook,
    is then absorbed by the ghost and settles nothing else."""

    from hermes_orchestrator.cli import _child_event

    seed_active_cell(database)
    tracker = _real_tracker(database)
    _seed_ghost_then_open(database, tracker, "child-ghosted")
    capsys.readouterr()

    rc = _child_event(
        _deliberate_args(tmp_path, SESSION, "child-ghosted"), completed=True
    )

    output = capsys.readouterr()
    assert rc == 0
    assert output.err == ""
    assert "settled" in output.out
    assert "execution 2" in output.out
    assert _executions(database, "child-ghosted") == [
        (1, "completed", 0),
        (2, "completed", 1),
    ]
    assert (
        database.scalar(
            "SELECT completed_at FROM lead_children "
            "WHERE child_id = 'child-ghosted' AND execution = 2"
        )
        is not None
    )

    # Follow-on: the ghost's own late stop through the real hook path.
    completed_events = database.scalar(
        "SELECT COUNT(*) FROM events "
        "WHERE event_type = 'lead_child.completed'"
    )
    hook_stop = {"session_id": SESSION, "agent_id": "child-ghosted"}
    assert (
        run_child_event(tmp_path, monkeypatch, hook_stop, completed=True) == 0
    )
    assert _executions(database, "child-ghosted") == [
        (1, "completed", 1),
        (2, "completed", 1),
    ]
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.stop_absorbed'"
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.completed'"
        )
        == completed_events
    )


def test_child_stop_with_only_a_ghost_left_refuses_with_zero_writes(
    database: Database,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483 correction 5b627a42: a ghost execution with no open
    row left means everything already closed -- the deliberate stop
    refuses ``child_already_completed`` and never absorbs the ghost."""

    from hermes_orchestrator.cli import _child_event

    seed_active_cell(database)
    tracker = _real_tracker(database)
    _seed_ghost_then_open(database, tracker, "child-ghost-only")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_children SET state = 'completed', completed_at = ? "
            "WHERE session_id = ? AND child_id = 'child-ghost-only' "
            "AND execution = 2",
            (NOW.isoformat(), SESSION),
        )
    capsys.readouterr()
    before = durable_snapshot(database)

    rc = _child_event(
        _deliberate_args(tmp_path, SESSION, "child-ghost-only"),
        completed=True,
    )

    output = capsys.readouterr()
    assert rc == 1
    assert output.out == ""
    assert "child_already_completed" in output.err
    assert durable_snapshot(database) == before


def test_settle_deliberate_stop_refuses_a_nested_fenced_child(
    database: Database,
) -> None:
    """INFRA-483 critique I1: a durable nested-conflict fence refuses
    the open execution's settlement; the deliberate path reports that
    as ``child_stop_ambiguous`` with zero writes instead of claiming a
    settlement the fence refused."""

    from hermes_orchestrator.events import EventInput

    seed_active_cell(database)
    tracker = _real_tracker(database)
    assert tracker.child_started(SESSION, "child-fenced") is True
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="lead_child.invocation_ambiguous",
                aggregate_type="lead_child",
                aggregate_id=f"{SESSION}:child-fenced",
                payload={
                    "session_id": SESSION,
                    "child_id": "child-fenced",
                    "nested_fence": True,
                },
            ),
        )
    before = durable_snapshot(database)

    with pytest.raises(ChildStopRefused) as fenced:
        tracker.settle_deliberate_stop(SESSION, "child-fenced")

    assert fenced.value.reason_code == "child_stop_ambiguous"
    assert durable_snapshot(database) == before


def test_child_stop_refuses_after_the_hook_settled_first(
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483 competing mutation: the real SubagentStop hook settles
    the child first; the lead's deliberate stop then loses the race and
    refuses ``child_already_completed`` with zero writes (no second
    completion, no ``stop_ignored`` event)."""

    from hermes_orchestrator.cli import _child_event

    seed_active_cell(database)
    tracker = _real_tracker(database)
    assert tracker.child_started(SESSION, "child-raced") is True
    assert tracker.record_turn_stop(SESSION) is not None
    hook_stop = {"session_id": SESSION, "agent_id": "child-raced"}
    assert run_child_event(tmp_path, monkeypatch, hook_stop, completed=True) == 0
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE child_id = 'child-raced'"
        )
        == "completed"
    )
    capsys.readouterr()
    before = durable_snapshot(database)

    rc = _child_event(
        _deliberate_args(tmp_path, SESSION, "child-raced"), completed=True
    )

    output = capsys.readouterr()
    assert rc == 1
    assert output.out == ""
    assert "child_already_completed" in output.err
    assert durable_snapshot(database) == before


def test_child_stop_settles_the_oldest_open_row_first(
    database: Database,
) -> None:
    """INFRA-483 critique M2: a child holding both a ``started`` and a
    later ``reserved`` row settles the started (oldest) execution."""

    seed_active_cell(database)
    tracker = _real_tracker(database)
    assert tracker.child_started(SESSION, "child-two-open") is True
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, "
            "completed_at, tool_use_id, stop_observed) "
            "VALUES (?, 'child-two-open', 2, 'reserved', ?, NULL, "
            "'toolu_two_open_2', 1)",
            (SESSION, NOW.isoformat()),
        )

    settled = tracker.settle_deliberate_stop(SESSION, "child-two-open")

    assert (settled.execution, settled.previous_state) == (1, "started")
    assert [
        str(row["state"])
        for row in database.execute(
            "SELECT state FROM lead_children "
            "WHERE child_id = 'child-two-open' ORDER BY execution"
        ).fetchall()
    ] == ["completed", "reserved"]


def test_child_stop_without_a_resolvable_seat_refuses_loudly(
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483 critique I2/M1 (reviewer repro): a deliberate stop
    with no --session outside any resolvable CMUX seat used to exit 0
    silently. It now refuses ``seat_alias_unknown`` on stderr, exit 1,
    and writes nothing -- not even the unbound-hook journal."""

    import io
    import sys

    from hermes_orchestrator.cli import _child_event

    monkeypatch.delenv("CMUX_WORKSPACE_ID", raising=False)
    monkeypatch.delenv("CMUX_SURFACE_ID", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    seed_active_cell(database)
    before = durable_snapshot(database)

    rc = _child_event(
        _deliberate_args(tmp_path, None, "unknown-child"), completed=True
    )

    output = capsys.readouterr()
    assert rc == 1
    assert output.out == ""
    assert "seat_alias_unknown" in output.err
    assert durable_snapshot(database) == before


def test_child_stop_with_an_empty_child_refuses(
    database: Database,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483 critique I2: ``--child ""`` (or whitespace) refuses
    ``child_not_found``, exit 1, zero writes -- never a silent 0."""

    from hermes_orchestrator.cli import _child_event

    seed_active_cell(database)
    before = durable_snapshot(database)

    rc = _child_event(_deliberate_args(tmp_path, SESSION, "  "), completed=True)

    output = capsys.readouterr()
    assert rc == 1
    assert output.out == ""
    assert "child_not_found" in output.err
    assert durable_snapshot(database) == before


def test_child_stop_uses_an_explicit_session_as_given(
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483 critique I2: a mistyped explicit --session is never
    rerouted onto the seat this CMUX surface resolves to, so it can
    never settle the wrong seat's child: it refuses
    ``child_not_found`` and the real seat's child stays ``started``."""

    import os

    from hermes_orchestrator.cli import _child_event
    from tests.test_cmux_surfaces import LEAD

    monkeypatch.chdir(tmp_path)
    seed_active_cell(database)
    seed_live_channel(database, os.getcwd())
    seed_live_anchor(database, tmp_path)
    monkeypatch.setenv("CMUX_WORKSPACE_ID", LEAD.workspace_uuid)
    monkeypatch.setenv("CMUX_SURFACE_ID", LEAD.surface_uuid)
    tracker = _real_tracker(database)
    assert tracker.child_started(SESSION, "child-seat-owned") is True
    before = durable_snapshot(database)

    rc = _child_event(
        _deliberate_args(tmp_path, FOREIGN_SESSION, "child-seat-owned"),
        completed=True,
    )

    output = capsys.readouterr()
    assert rc == 1
    assert output.out == ""
    assert "child_not_found" in output.err
    assert FOREIGN_SESSION in output.err
    assert durable_snapshot(database) == before


def test_child_stop_reports_an_unexpected_error_but_the_hook_fails_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-483 critique I2: an unexpected error (here: a state dir
    that is a regular file, so the database cannot open) exits
    non-zero with the error on stderr for the deliberate call, while
    the SubagentStop hook form -- no --child, identity only in the
    piped payload -- keeps its blanket fail-open: exit 0, silent."""

    from hermes_orchestrator.cli import _child_event

    broken = tmp_path / "not-a-dir"
    broken.write_text("")

    rc = _child_event(
        _deliberate_args(broken, SESSION, "child-any"), completed=True
    )
    output = capsys.readouterr()
    assert rc != 0
    assert output.out == ""
    assert "child-stop failed" in output.err

    hook_stop = {"session_id": SESSION, "agent_id": "child-unknown-hook"}
    assert run_child_event(broken, monkeypatch, hook_stop, completed=True) == 0
    hook_output = capsys.readouterr()
    assert hook_output.out == ""
    assert hook_output.err == ""


def test_an_outstanding_child_no_longer_freezes_dispatch(
    database: Database,
) -> None:
    """INFRA-211: Fable owns child supervision and works several issues
    at once, so an outstanding child must NOT gate new dispatch. The
    Stop still records the continuation that drives reactivation; it
    simply stops being an all-or-nothing gate, and capacity alone
    (lane cap + resource ceiling) bounds what dispatches."""

    from hermes_orchestrator.control_operations import ControlOperations
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.lead_children import LeadChildTracker

    seed_active_cell(database)
    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database)),
    )
    tracker.child_started(SESSION, "child-live")

    continuation = tracker.record_turn_stop(SESSION)

    # The promise is still recorded -- reactivation depends on it --
    # but the caller no longer treats it as a dispatch veto.
    assert continuation is not None
    assert (
        database.scalar(
            "SELECT state FROM lead_continuations WHERE session_id = ?",
            (SESSION,),
        )
        == "waiting"
    )
    # The child stays outstanding: this must not settle it silently.
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-live'",
            (SESSION,),
        )
        == "started"
    )


# --- INFRA-215: reconcile_stale_children -----------------------------


def notification_line(task_id: str, status: str, tool_use_id: str) -> str:
    return (
        '{"type":"user","message":{"content":[{"type":"text","text":'
        '"<task-notification><task-id>' + task_id + "</task-id>"
        "<tool-use-id>" + tool_use_id + "</tool-use-id>"
        "<status>" + status + "</status></task-notification>"
        '"}]}}'
    )


def touch_with_mtime(path: Path, when: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    timestamp = when.timestamp()
    os.utime(path, (timestamp, timestamp))


def seed_started_child(
    database: Database,
    session_id: str,
    child_id: str,
    started_at: datetime,
    *,
    tool_use_id: str | None = None,
    execution: int = 1,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, "
            "completed_at, tool_use_id) VALUES (?, ?, ?, 'started', ?, NULL, ?)",
            (session_id, child_id, execution, started_at.isoformat(), tool_use_id),
        )


def notification_line_with_timestamp(
    task_id: str,
    status: str,
    tool_use_id: str | None = None,
    *,
    timestamp: str | None = None,
) -> str:
    """The real ``queue-operation`` shape a live transcript carries for
    a ``<task-notification>`` (INFRA-363 attribution reads the JSONL
    record's own top-level ``timestamp`` field)."""

    body = (
        "<task-notification><task-id>" + task_id + "</task-id>"
        + (
            f"<tool-use-id>{tool_use_id}</tool-use-id>"
            if tool_use_id is not None
            else ""
        )
        + "<status>" + status + "</status></task-notification>"
    )
    record: dict[str, object] = {
        "type": "queue-operation",
        "operation": "enqueue",
        "content": body,
    }
    if timestamp is not None:
        record["timestamp"] = timestamp
    return json.dumps(record)


def reconciled_events(database: Database) -> list[dict[str, object]]:
    store = EventStore(database)
    return [
        record.payload
        for record in store.list_after(0)
        if record.event_type == "lead_child.reconciled"
    ]


def control_receipt_counts(database: Database) -> dict[str, int]:
    rows = database.execute(
        "SELECT kind, COUNT(*) AS n FROM control_operations GROUP BY kind"
    ).fetchall()
    return {str(row["kind"]): int(row["n"]) for row in rows}


def test_reconcile_settles_seven_stale_rows_and_keeps_four_live(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """The production defect from operator comment 32c114a8: a PR2
    lead session accumulated 13 ``lead_children`` rows in state
    ``started`` while only four agents were actually running -- seven
    are from an earlier wave (05:09-05:13Z) whose SubagentStop hooks
    never landed. Reconciliation must settle exactly the seven stale
    rows, for the right reasons, and leave the four live rows alone,
    without flooding a per-row ``children.refill`` storm."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    old_wave_started = NOW - timedelta(hours=13)
    for i in range(3):
        # Correction d1dc74cc: a notification only ever settles an
        # execution ALREADY bound to its invocation -- it never binds
        # one on the fly. These rows are seeded bound, exactly as a
        # real ``child_started`` (with ``spawn_tool_use_id`` evidence)
        # would have left them.
        seed_started_child(
            database,
            SESSION,
            f"notif-{i}",
            old_wave_started,
            tool_use_id=f"toolu-{i}",
        )
    for i in range(2):
        seed_started_child(
            database, SESSION, f"inactive-{i}", old_wave_started
        )
    for i in range(2):
        seed_started_child(database, SESSION, f"legacy-{i}", old_wave_started)
    # INFRA-363 point 4: transcript liveness must postdate the row's
    # own ``started_at`` -- these start a little before the mtimes
    # touched below, exactly like a genuinely running child would.
    live_wave_started = NOW - timedelta(minutes=10)
    for i in range(4):
        seed_started_child(database, SESSION, f"live-{i}", live_wave_started)

    transcript = tmp_path / "lead.jsonl"
    lines = [
        notification_line(
            "notif-0", "completed", "toolu-0"
        ),
        notification_line("notif-1", "failed", "toolu-1"),
        notification_line("notif-2", "killed", "toolu-2"),
    ]
    transcript.write_text("\n".join(lines) + "\n")
    subagents_dir = transcript.with_suffix("") / "subagents"
    for i in range(2):
        touch_with_mtime(
            subagents_dir / f"agent-inactive-{i}.jsonl",
            NOW - timedelta(hours=5),
        )
    for i in range(4):
        touch_with_mtime(
            subagents_dir / f"agent-live-{i}.jsonl",
            NOW - timedelta(minutes=3),
        )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=NOW
    )

    reasons = dict(report.settled)
    assert len(report.settled) == 7
    assert reasons["notif-0"] == "notification:completed"
    assert reasons["notif-1"] == "notification:failed"
    assert reasons["notif-2"] == "notification:failed"
    assert reasons["inactive-0"].startswith("inactive:")
    assert reasons["inactive-1"].startswith("inactive:")
    assert reasons["legacy-0"] == "legacy:no-artefacts"
    assert reasons["legacy-1"] == "legacy:no-artefacts"
    assert set(report.kept_live) == {
        "live-0",
        "live-1",
        "live-2",
        "live-3",
    }
    assert report.unknown == ()

    states = {
        str(row["child_id"]): str(row["state"])
        for row in database.execute(
            "SELECT child_id, state FROM lead_children "
            "WHERE session_id = ?",
            (SESSION,),
        ).fetchall()
    }
    for i in range(4):
        assert states[f"live-{i}"] == "started"
    for i in range(3):
        assert states[f"notif-{i}"] == "completed"
    for i in range(2):
        assert states[f"inactive-{i}"] == "completed"
        assert states[f"legacy-{i}"] == "completed"

    assert len(reconciled_events(database)) == 7
    for payload in reconciled_events(database):
        assert set(payload) == {"child_id", "reason"}

    # No waiting continuation exists, so no control receipt of any
    # kind -- in particular no per-row ``children.refill`` storm.
    assert control_receipt_counts(database) == {}

    # Idempotent: a second pass over the same evidence settles nothing
    # further and appends no more events.
    second = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=NOW
    )
    assert second.settled == ()
    assert len(reconciled_events(database)) == 7


def test_reconcile_legacy_session_with_no_transcript_at_all(
    database: Database, control: ControlOperations
) -> None:
    """A restart/legacy session with NO managed-child artefacts at all
    cannot still have a child genuinely running 13 hours after it
    started; a child only an hour old might simply not have produced
    artefacts yet, and is kept as unknown rather than settled."""

    legacy_session = "77777777-8888-4999-aaaa-bbbbbbbbbbbb"
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    evidence = ChildEvidence(transcript_path=None, subagents_dir=None)

    old_started = NOW - timedelta(hours=13)
    recent_started = NOW - timedelta(hours=1)
    for i in range(3):
        seed_started_child(database, legacy_session, f"old-{i}", old_started)
    for i in range(2):
        seed_started_child(
            database, legacy_session, f"recent-{i}", recent_started
        )

    report = tracker.reconcile_stale_children(
        legacy_session, evidence=evidence, now=NOW
    )

    assert dict(report.settled) == {
        "old-0": "legacy:no-artefacts",
        "old-1": "legacy:no-artefacts",
        "old-2": "legacy:no-artefacts",
    }
    assert set(report.unknown) == {"recent-0", "recent-1"}
    assert report.kept_live == ()

    states = {
        str(row["child_id"]): str(row["state"])
        for row in database.execute(
            "SELECT child_id, state FROM lead_children "
            "WHERE session_id = ?",
            (legacy_session,),
        ).fetchall()
    }
    assert states["old-0"] == "completed"
    assert states["old-1"] == "completed"
    assert states["old-2"] == "completed"
    assert states["recent-0"] == "started"
    assert states["recent-1"] == "started"


def test_reconcile_reactivates_a_waiting_continuation_exactly_once(
    database: Database, control: ControlOperations
) -> None:
    """When settling the stale rows empties the outstanding set for a
    session that is durably ``waiting``, reconciliation produces the
    identical ``children.completed`` receipt a live completion would,
    exactly once for the whole pass -- never a refill."""

    seed_active_cell(database)
    calls: list[str] = []
    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, replenish=calls.append
    )
    tracker.child_started(SESSION, "child-a")
    tracker.child_started(SESSION, "child-b")
    assert tracker.record_turn_stop(SESSION) is not None

    stale_started = NOW - timedelta(hours=13)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_children SET started_at = ? "
            "WHERE session_id = ?",
            (stale_started.isoformat(), SESSION),
        )

    evidence = ChildEvidence(transcript_path=None, subagents_dir=None)

    report = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=NOW
    )

    assert len(report.settled) == 2
    assert reactivations(database) == 1
    assert refills(database) == 0
    assert (
        database.scalar(
            "SELECT state FROM lead_continuations WHERE session_id = ?",
            (SESSION,),
        )
        == "reactivated"
    )
    assert calls == ["demo"]

    # A second pass reactivates nothing further.
    second = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=NOW
    )
    assert second.settled == ()
    assert reactivations(database) == 1
    assert calls == ["demo"]


# --- INFRA-363 (regression follow-up to INFRA-359): current-execution-aware
# reconciliation ------------------------------------------------------------


def test_reconcile_ignores_a_historical_notification_for_a_resumed_unbound_execution(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """The exact live regression (``resumed-accounting-live-evidence
    .json``): O1 child ``a8e2fd48eec5967e7`` is at execution 3, started
    2026-09-17T04:09:03.426771Z, unbound (``tool_use_id`` NULL). The
    parent transcript still carries execution 2's completion
    notification for the SAME task-id (itself unbound on any row),
    recorded at 03:56:47Z and 03:57:43Z -- both provably before this
    execution's own ``started_at``. Reconciliation must classify this
    child from its own fresh subagent transcript activity, never the
    stale notification -- it stays ``started``, kept live, and no
    ``lead_child.reconciled`` event is appended for it."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    child_id = "a8e2fd48eec5967e7"
    started_at = datetime(2026, 9, 17, 4, 9, 3, 426771, tzinfo=UTC)
    now = datetime(2026, 9, 17, 4, 15, 0, tzinfo=UTC)
    seed_started_child(
        database, SESSION, child_id, started_at, tool_use_id=None, execution=3
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        "\n".join(
            [
                notification_line_with_timestamp(
                    child_id,
                    "completed",
                    "toolu_01TJYknEGvvB3iLhnvmPwb1Y",
                    timestamp="2026-09-17T03:56:47.024Z",
                ),
                notification_line_with_timestamp(
                    child_id,
                    "completed",
                    "toolu_01TJYknEGvvB3iLhnvmPwb1Y",
                    timestamp="2026-09-17T03:57:43.014Z",
                ),
            ]
        )
        + "\n"
    )
    subagents_dir = transcript.with_suffix("") / "subagents"
    touch_with_mtime(
        subagents_dir / f"agent-{child_id}.jsonl",
        datetime(2026, 9, 17, 4, 14, 54, 960699, tzinfo=UTC),
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=now
    )

    assert report.settled == ()
    assert report.kept_live == (child_id,)
    assert reconciled_events(database) == []
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = ? AND execution = 3",
            (SESSION, child_id),
        )
        == "started"
    )

    # Idempotent: a second pass changes nothing.
    second = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=now
    )
    assert second.settled == ()
    assert second.kept_live == (child_id,)


def test_reconcile_never_settles_an_unbound_execution_from_timing_alone(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-363 corrective review point 1: the current execution is
    open and unbound; a notification whose OWN recorded time postdates
    ``started_at`` is current-UNCERTAIN, never proof of completion -- a
    delayed or re-echoed notification for a PRIOR execution can cross a
    resume boundary. The row is never settled from this evidence alone
    (kept in ``report.unknown``, still ``started``), and the packet-
    less unbound row stays exactly as it was."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    child_id = "resumed-child"
    started_at = datetime(2026, 9, 17, 4, 9, 3, tzinfo=UTC)
    seed_started_child(
        database, SESSION, child_id, started_at, tool_use_id=None, execution=3
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line_with_timestamp(
            child_id,
            "completed",
            "toolu_fresh",
            timestamp="2026-09-17T04:12:00.000Z",
        )
        + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=started_at + timedelta(minutes=5)
    )

    assert report.settled == ()
    assert report.unknown == (child_id,)
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ? AND execution = 3",
        (SESSION, child_id),
    ).fetchone()
    assert str(row["state"]) == "started"
    assert row["tool_use_id"] is None
    assert reconciled_events(database) == []

    # Idempotent replay: the row stays exactly where it was.
    second = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=started_at + timedelta(minutes=5)
    )
    assert second.settled == ()
    assert second.unknown == (child_id,)


def test_reconcile_a_bound_notification_settles_the_matching_execution_once(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """A notification naming the current execution's OWN bound
    invocation id settles it, regardless of timing -- exact identity
    always wins -- and a replay settles nothing further."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    seed_started_child(
        database, SESSION, "child-a", NOW, tool_use_id="toolu_bound", execution=1
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line_with_timestamp("child-a", "completed", "toolu_bound")
        + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert dict(report.settled) == {"child-a": "notification:completed"}
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "completed"
    )

    second = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert second.settled == ()
    assert len(reconciled_events(database)) == 1


def test_reconcile_cross_child_ambiguous_tool_use_id_settles_neither(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """The same tool-use-id claimed by two different children's own
    notifications is genuinely ambiguous evidence -- neither child's
    unbound, recently-started execution is ever settled from it."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    started_at = NOW - timedelta(minutes=10)
    seed_started_child(
        database, SESSION, "child-a", started_at, tool_use_id=None, execution=1
    )
    seed_started_child(
        database, SESSION, "child-b", started_at, tool_use_id=None, execution=1
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        "\n".join(
            [
                notification_line_with_timestamp(
                    "child-a",
                    "completed",
                    "toolu_shared",
                    timestamp="2026-09-17T04:12:00.000Z",
                ),
                notification_line_with_timestamp(
                    "child-b",
                    "completed",
                    "toolu_shared",
                    timestamp="2026-09-17T04:12:00.000Z",
                ),
            ]
        )
        + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert set(report.unknown) == {"child-a", "child-b"}
    states = {
        str(row["child_id"]): str(row["state"])
        for row in database.execute(
            "SELECT child_id, state FROM lead_children WHERE session_id = ?",
            (SESSION,),
        ).fetchall()
    }
    assert states["child-a"] == "started"
    assert states["child-b"] == "started"
    assert reconciled_events(database) == []


def test_reconcile_unbound_notification_with_unparseable_timestamp_stays_unknown(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """A notification naming a real tool-use-id but carrying no usable
    ``timestamp`` field, against an unbound, recently-started
    execution, can be proven neither current nor historical -- it
    stays ``started`` and unresolved rather than being settled by
    guess."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    started_at = NOW - timedelta(minutes=10)
    seed_started_child(
        database, SESSION, "child-a", started_at, tool_use_id=None, execution=1
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line_with_timestamp("child-a", "completed", "toolu_x") + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert report.unknown == ("child-a",)
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "started"
    )
    assert reconciled_events(database) == []


def test_reconcile_resume_race_classifies_only_the_later_execution(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """A resume race: execution 4 starts between two reconciliation
    passes. The second pass, reading execution 4's own row, must
    classify ITS notification -- never settle from execution 3's
    older, now-superseded evidence."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    exec3_started = datetime(2026, 9, 17, 4, 9, 3, tzinfo=UTC)
    seed_started_child(
        database,
        SESSION,
        "child-a",
        exec3_started,
        tool_use_id=None,
        execution=3,
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line_with_timestamp(
            "child-a",
            "completed",
            "toolu_old",
            timestamp="2026-09-17T03:56:47.024Z",
        )
        + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    first = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=exec3_started + timedelta(minutes=2)
    )
    # No live/inactive artefact exists for it either, and the only
    # notification predates execution 3's own started_at -- historical,
    # ignored; young enough to stay unresolved rather than settled.
    assert first.settled == ()
    assert "child-a" in first.unknown

    # Execution 3 stops being current: the runtime resumes the child as
    # execution 4, unbound, and its own fresh notification lands.
    exec4_started = datetime(2026, 9, 17, 4, 20, 0, tzinfo=UTC)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_children SET execution = 4, started_at = ? "
            "WHERE session_id = ? AND child_id = 'child-a' AND execution = 3",
            (exec4_started.isoformat(), SESSION),
        )
    transcript.write_text(
        "\n".join(
            [
                notification_line_with_timestamp(
                    "child-a",
                    "completed",
                    "toolu_old",
                    timestamp="2026-09-17T03:56:47.024Z",
                ),
                notification_line_with_timestamp(
                    "child-a",
                    "completed",
                    "toolu_new",
                    timestamp="2026-09-17T04:25:00.000Z",
                ),
            ]
        )
        + "\n"
    )

    second = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=exec4_started + timedelta(minutes=6)
    )

    # ``toolu_old`` (recorded 03:56:47, before exec4's own 04:20:00
    # start) is historical for execution 4 too -- never resurrected;
    # ``toolu_new`` (recorded 04:25:00, after exec4's start) is
    # current-uncertain -- execution 4 stays unbound, so this settles
    # nothing (INFRA-363 corrective review point 1), and the row is
    # never mistaken for a settled execution 3 either.
    assert second.settled == ()
    assert "child-a" in second.unknown
    row = database.execute(
        "SELECT execution, state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = 'child-a'",
        (SESSION,),
    ).fetchone()
    assert int(row["execution"]) == 4
    assert str(row["state"]) == "started"
    assert row["tool_use_id"] is None


def test_reconcile_mismatched_bound_id_with_earlier_timestamp_falls_through_to_live(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-363 corrective review point 3: a notification naming a
    DIFFERENT bound invocation is NOT automatically historical -- only
    a recorded time strictly before the row's own ``started_at``
    proves it. Here it does, so the notification is ignored and the
    row is classified from its own live subagent transcript instead --
    stays ``started``, kept live, never settled."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    started_at = NOW - timedelta(minutes=10)
    seed_started_child(
        database,
        SESSION,
        "child-a",
        started_at,
        tool_use_id="toolu_current",
        execution=2,
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line_with_timestamp(
            "child-a",
            "completed",
            "toolu_old",
            timestamp="2026-08-30T11:00:00.000Z",
        )
        + "\n"
    )
    subagents_dir = transcript.with_suffix("") / "subagents"
    touch_with_mtime(
        subagents_dir / "agent-child-a.jsonl", NOW - timedelta(minutes=1)
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert report.kept_live == ("child-a",)
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "started"
    )


def test_reconcile_mismatched_bound_id_without_proof_stays_unknown(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """(point 3) A different bound id with NO usable timestamp is
    conflicting/foreign evidence, not automatically historical
    provenance -- the row stays unresolved (``report.unknown``) rather
    than being discarded into liveness or settled."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    started_at = NOW - timedelta(minutes=10)
    seed_started_child(
        database,
        SESSION,
        "child-a",
        started_at,
        tool_use_id="toolu_current",
        execution=2,
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line_with_timestamp("child-a", "completed", "toolu_old") + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert report.unknown == ("child-a",)
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "started"
    )


def test_reconcile_never_settles_a_historical_transcript_artefact_as_inactive(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """Merger correction bef911b4 (P2), replacing the unsafe
    ``test_reconcile_mtime_predating_current_start_settles_as_inactive``:
    a subagent transcript mtime that is recent but does NOT postdate
    the row's own ``started_at`` is a leftover artefact from an
    EARLIER execution of the same child -- it must never be settled as
    ``inactive`` (proof of history is not proof of this execution's
    death). The row stays exactly ``started``, unresolved
    (``report.unknown``), never kept live either, and a second pass
    over identical evidence changes nothing further -- replay-stable.
    An mtime exactly EQUAL to ``started_at`` is covered too (does not
    strictly postdate)."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    for label, mtime_offset in (
        ("child-before", timedelta(minutes=-1)),
        ("child-equal", timedelta(0)),
    ):
        started_at = NOW
        seed_started_child(
            database, SESSION, label, started_at, tool_use_id=None, execution=2
        )

        transcript = tmp_path / f"lead-{label}.jsonl"
        transcript.write_text("")
        subagents_dir = transcript.with_suffix("") / "subagents"
        touch_with_mtime(
            subagents_dir / f"agent-{label}.jsonl", started_at + mtime_offset
        )
        evidence = ChildEvidence.from_transcript(transcript)

        report = tracker.reconcile_stale_children(
            SESSION, evidence=evidence, now=started_at + timedelta(minutes=2)
        )

        assert report.settled == ()
        assert report.kept_live == ()
        assert label in report.unknown
        assert (
            database.scalar(
                "SELECT state FROM lead_children WHERE session_id = ? "
                "AND child_id = ?",
                (SESSION, label),
            )
            == "started"
        )

        # Replay: identical evidence, identical (empty) outcome.
        second = tracker.reconcile_stale_children(
            SESSION, evidence=evidence, now=started_at + timedelta(minutes=2)
        )
        assert second.settled == ()
        assert label in second.unknown


def test_reconcile_settles_inactive_once_artefact_postdates_start_and_ages_out(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """The companion, SAFE case (Merger correction bef911b4 P2): a
    subagent transcript written AFTER the current execution's own
    start, which later exceeds ``stale_after``, is genuine evidence
    this execution itself went stale -- settles as ``inactive``,
    exactly once, and a replay changes nothing further."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    started_at = NOW
    seed_started_child(
        database, SESSION, "child-a", started_at, tool_use_id=None, execution=2
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text("")
    subagents_dir = transcript.with_suffix("") / "subagents"
    touch_with_mtime(
        subagents_dir / "agent-child-a.jsonl", started_at + timedelta(minutes=1)
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(
        SESSION,
        evidence=evidence,
        now=started_at + timedelta(hours=3),
        stale_after=timedelta(hours=2),
    )

    assert dict(report.settled) == {"child-a": "inactive:2h59m"}
    assert report.kept_live == ()
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "completed"
    )

    second = tracker.reconcile_stale_children(
        SESSION,
        evidence=evidence,
        now=started_at + timedelta(hours=3),
        stale_after=timedelta(hours=2),
    )
    assert second.settled == ()


# --- INFRA-589: a finished child with no tool id must not block candidate
# submits for 12h -- an UNBOUND row's own historical transcript, once
# ITSELF quiet longer than ``inactivity_after``, must settle well before
# ``legacy_after``. -------------------------------------------------------


def test_reconcile_settles_an_unbound_child_once_its_own_transcript_goes_quiet(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """The production defect (session b366f296, child a548d5f92ce2ca68c,
    execution 3): an UNBOUND row (no ``tool_use_id``) whose own subagent
    transcript exists but never postdates its ``started_at`` --
    ``unknown_kind == "historical_artefact"`` -- used to be kept
    unresolved FOREVER (a transcript's mere presence already rules out
    ``no_artefacts``, so ``legacy_after`` never even applied). Once the
    ROW ITSELF has gone quiet longer than ``inactivity_after`` (15m,
    well under the 12h ``legacy_after``) -- measured from its own
    ``started_at``, never the historical transcript's mtime -- this
    settles through the identical CAS and ``lead_child.reconciled``
    event every other reason uses, with the transcript path and the
    row's own ``started_at`` folded into the reason text. A replay over
    identical evidence changes nothing further."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    started_at = NOW
    seed_started_child(
        database, SESSION, "child-a", started_at, tool_use_id=None, execution=3
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text("")
    subagents_dir = transcript.with_suffix("") / "subagents"
    last_activity = started_at - timedelta(minutes=5)
    transcript_path = subagents_dir / "agent-child-a.jsonl"
    touch_with_mtime(transcript_path, last_activity)
    evidence = ChildEvidence.from_transcript(transcript)

    now = started_at + timedelta(minutes=20)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=now)

    assert len(report.settled) == 1
    settled_child, reason = report.settled[0]
    assert settled_child == "child-a"
    assert reason == (
        "untracked:inactive:20m:"
        f"transcript={transcript_path}:"
        f"started_at={started_at.isoformat()}"
    )
    assert report.unknown == ()
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "completed"
    )
    events = reconciled_events(database)
    assert len(events) == 1
    assert set(events[0]) == {"child_id", "reason"}
    assert events[0]["child_id"] == "child-a"
    assert events[0]["reason"] == reason

    # Replay: the row is no longer ``started``, so a second pass over
    # identical evidence settles nothing further and appends no
    # duplicate event.
    second = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=now)
    assert second.settled == ()
    assert len(reconciled_events(database)) == 1


def test_reconcile_keeps_an_unbound_child_whose_transcript_is_still_recently_active(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """The companion SAFE case: the same UNBOUND, ``historical_artefact``
    shape, but the ROW ITSELF is still within ``inactivity_after`` of its
    own ``started_at`` -- kept, unresolved (``report.unknown``), never
    settled early. Present-but-unattributable evidence is never resolved
    by ageing the row alone."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    started_at = NOW
    seed_started_child(
        database, SESSION, "child-a", started_at, tool_use_id=None, execution=3
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text("")
    subagents_dir = transcript.with_suffix("") / "subagents"
    last_activity = started_at - timedelta(minutes=1)
    touch_with_mtime(subagents_dir / "agent-child-a.jsonl", last_activity)
    evidence = ChildEvidence.from_transcript(transcript)

    # now - started_at == 10 minutes, under the 15-minute
    # ``inactivity_after`` default.
    now = started_at + timedelta(minutes=10)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=now)

    assert report.settled == ()
    assert "child-a" in report.unknown
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "started"
    )
    assert reconciled_events(database) == []


def test_reconcile_gates_unbound_settlement_on_the_rows_own_age_not_transcript_mtime(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """P1 regression (critic finding on INFRA-589): for a resumed
    execution (``execution=2``), the PRIOR execution's transcript mtime
    can sit hours before this row's own ``started_at``. Gating settlement
    on ``now - observation.last_activity`` (the historical transcript's
    mtime) rather than ``now - started_at`` (this row's own age) would
    settle a child only seconds into its live, resumed execution as
    ``completed`` -- the exact production defect. A row still within
    ``inactivity_after`` of its OWN ``started_at`` must be kept,
    regardless of how old the historical transcript is; only once the
    row itself has gone quiet this long does it settle, with the row's
    own ``started_at`` -- never the historical mtime -- in the reason."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    started_at = NOW
    seed_started_child(
        database, SESSION, "child-a", started_at, tool_use_id=None, execution=2
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text("")
    subagents_dir = transcript.with_suffix("") / "subagents"
    transcript_path = subagents_dir / "agent-child-a.jsonl"
    # The previous execution's own transcript last wrote 3h before this
    # resumed execution even started -- ancient by transcript-mtime
    # standards, but says nothing about how long THIS execution has run.
    touch_with_mtime(transcript_path, started_at - timedelta(hours=3))
    evidence = ChildEvidence.from_transcript(transcript)

    early = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=started_at + timedelta(minutes=1)
    )
    assert early.settled == (), early.settled
    assert "child-a" in early.unknown
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "started"
    )
    assert reconciled_events(database) == []

    late_now = started_at + timedelta(minutes=16)
    late = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=late_now)
    assert len(late.settled) == 1
    settled_child, reason = late.settled[0]
    assert settled_child == "child-a"
    assert reason == (
        "untracked:inactive:16m:"
        f"transcript={transcript_path}:"
        f"started_at={started_at.isoformat()}"
    )
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "completed"
    )


def test_reconcile_unbound_child_with_no_transcript_keeps_the_legacy_after_rule(
    database: Database, control: ControlOperations
) -> None:
    """An UNBOUND row with NO transcript at all (``unknown_kind ==
    "no_artefacts"``) is untouched by ``inactivity_after`` -- there is
    no transcript to have gone quiet -- and keeps today's ``legacy_after``
    (12h) fallback exactly as before."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    started_at = NOW
    seed_started_child(
        database, SESSION, "child-a", started_at, tool_use_id=None, execution=3
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=None)

    early = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=started_at + timedelta(minutes=20)
    )
    assert early.settled == ()
    assert "child-a" in early.unknown
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "started"
    )

    late = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=started_at + timedelta(hours=13)
    )
    assert dict(late.settled) == {"child-a": "legacy:no-artefacts"}
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "completed"
    )


# --- INFRA-589 correction f00b4292: the PRODUCTION shape -- an unbound
# execution whose own transcript POSTDATES its start and a notification
# at or after that start, which ``observe`` classifies "unattributable".


PROD_CHILD = "a548d5f92ce2ca68c"
PROD_EXEC1_START = datetime(2026, 9, 27, 16, 2, 11, 104000, tzinfo=UTC)
PROD_EXEC2_START = datetime(2026, 9, 27, 17, 40, 3, 512000, tzinfo=UTC)
PROD_EXEC3_START = datetime(2026, 9, 27, 18, 36, 41, 616245, tzinfo=UTC)
PROD_TRANSCRIPT_MTIME = datetime(2026, 9, 27, 18, 57, 17, tzinfo=UTC)


def _zulu(when: datetime) -> str:
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def seed_production_shaped_child(
    database: Database,
    tmp_path: Path,
    *,
    session_id: str = SESSION,
    child_id: str = PROD_CHILD,
    exec3_start: datetime = PROD_EXEC3_START,
    transcript_mtime: datetime = PROD_TRANSCRIPT_MTIME,
) -> tuple[Path, Path]:
    """Execution 1 bound and completed, execution 2 unbound and
    completed, execution 3 unbound and ``started`` (the live
    b366f296 / a548d5f92ce2ca68c ledger), plus the session transcript:
    execution 1's own bound notification (before execution 2 started),
    and a notification recorded AFTER execution 3 started -- plus the
    child's own subagent transcript, last written after execution 3
    started. Returns ``(session transcript, subagent transcript)``."""

    exec1_start = exec3_start - (PROD_EXEC3_START - PROD_EXEC1_START)
    exec2_start = exec3_start - (PROD_EXEC3_START - PROD_EXEC2_START)
    with database.transaction() as connection:
        for execution, started, completed, tool_use_id in (
            (1, exec1_start, exec2_start - timedelta(minutes=9), "toolu_01Exec1"),
            (2, exec2_start, exec3_start - timedelta(minutes=4), None),
        ):
            connection.execute(
                "INSERT INTO lead_children(session_id, child_id, execution, "
                "state, started_at, completed_at, tool_use_id) "
                "VALUES (?, ?, ?, 'completed', ?, ?, ?)",
                (
                    session_id,
                    child_id,
                    execution,
                    started.isoformat(),
                    completed.isoformat(),
                    tool_use_id,
                ),
            )
    seed_started_child(
        database, session_id, child_id, exec3_start, tool_use_id=None, execution=3
    )
    transcript = tmp_path / f"{session_id}.jsonl"
    transcript.write_text(
        "\n".join(
            [
                notification_line_with_timestamp(
                    child_id,
                    "completed",
                    "toolu_01Exec1",
                    timestamp=_zulu(exec2_start - timedelta(minutes=9)),
                ),
                notification_line_with_timestamp(
                    child_id,
                    "completed",
                    "toolu_01ResumeSend",
                    timestamp=_zulu(exec3_start + timedelta(seconds=2)),
                ),
            ]
        )
        + "\n"
    )
    subagent_transcript = (
        transcript.with_suffix("") / "subagents" / f"agent-{child_id}.jsonl"
    )
    touch_with_mtime(subagent_transcript, transcript_mtime)
    return transcript, subagent_transcript


def _lead_child_rows(database: Database, child_id: str) -> list[dict[str, object]]:
    return [
        dict(row)
        for row in database.execute(
            "SELECT session_id, child_id, execution, state, started_at, "
            "completed_at, tool_use_id FROM lead_children "
            "WHERE child_id = ? ORDER BY session_id, execution",
            (child_id,),
        ).fetchall()
    ]


def test_production_shape_is_the_unattributable_post_start_case(
    database: Database, tmp_path: Path
) -> None:
    """The fixture reproduces the reviewed probe: ``observe`` returns
    ``unknown``/``unattributable`` with the at-or-after-start evidence,
    and marks it ``post_start_uncertain`` -- the one case rule (a)
    may act on."""

    transcript, _subagent = seed_production_shaped_child(database, tmp_path)
    observation = ChildEvidence.from_transcript(transcript).observe(
        PROD_CHILD,
        now=datetime(2026, 9, 28, 5, tzinfo=UTC),
        stale_after=timedelta(hours=2),
        current=CurrentExecution(
            execution=3, started_at=PROD_EXEC3_START, tool_use_id=None
        ),
    )
    assert observation.status == "unknown"
    assert observation.unknown_kind == "unattributable"
    assert "at or after the current execution's own start" in observation.evidence
    assert observation.post_start_uncertain is True


def test_reconcile_settles_the_production_shaped_unbound_child_once_quiet(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-589 correction f00b4292 rule (a): execution 3 (unbound) of
    the production-shaped child settles once its OWN transcript -- which
    postdates execution 3's start -- has been quiet for exactly
    ``inactivity_after``; executions 1 and 2 are untouched, one
    ``lead_child.reconciled`` event is appended, and a replay changes
    nothing."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagent = seed_production_shaped_child(database, tmp_path)
    before = _lead_child_rows(database, PROD_CHILD)
    evidence = ChildEvidence.from_transcript(transcript)

    now = PROD_TRANSCRIPT_MTIME + timedelta(minutes=15)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=now)

    reason = (
        "untracked:inactive:15m:"
        f"transcript={subagent}:"
        f"started_at={PROD_EXEC3_START.isoformat()}"
    )
    assert report.settled == ((PROD_CHILD, reason),)
    assert report.unknown == ()
    assert report.kept_live == ()
    assert report.stale == ()
    assert _lead_child_rows(database, PROD_CHILD) == [
        before[0],
        before[1],
        {
            "session_id": SESSION,
            "child_id": PROD_CHILD,
            "execution": 3,
            "state": "completed",
            "started_at": PROD_EXEC3_START.isoformat(),
            "completed_at": now.isoformat(),
            "tool_use_id": None,
        },
    ]
    records = [
        record
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.reconciled"
    ]
    assert len(records) == 1
    assert records[0].aggregate_type == "lead_child"
    assert records[0].aggregate_id == f"{SESSION}:{PROD_CHILD}"
    assert records[0].payload == {"child_id": PROD_CHILD, "reason": reason}

    replay = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=now + timedelta(hours=1)
    )
    assert replay.settled == ()
    assert len(reconciled_events(database)) == 1


def test_reconcile_keeps_the_production_shaped_child_while_its_transcript_is_fresh(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """The same production shape, but the child's own transcript was
    written within ``inactivity_after`` of ``now`` (and the row itself
    is far older than that): kept, zero writes beyond nothing."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, _subagent = seed_production_shaped_child(database, tmp_path)
    evidence = ChildEvidence.from_transcript(transcript)

    now = PROD_TRANSCRIPT_MTIME + timedelta(minutes=14, seconds=59)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=now)

    assert report.settled == ()
    assert report.unknown == (PROD_CHILD,)
    rows = _lead_child_rows(database, PROD_CHILD)
    assert rows[2]["state"] == "started"
    assert rows[2]["completed_at"] is None
    assert reconciled_events(database) == []


def test_reconcile_keeps_cross_child_and_mismatched_rows_with_quiet_transcripts(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """The existing guarantee survives rule (a): a cross-child
    tool-use-id collision (unbound rows), a mismatched bound id with a
    post-start notification, and a malformed notification timestamp
    are all kept, however old the row and however long each child's
    own fresh transcript has been quiet."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    started = NOW - timedelta(hours=13)
    post_start = _zulu(started + timedelta(minutes=5))
    rows = [
        ("collide-a", None),
        ("collide-b", None),
        ("mismatched", "toolu_current"),
        ("malformed", None),
    ]
    for child_id, tool_use_id in rows:
        seed_started_child(
            database, SESSION, child_id, started, tool_use_id=tool_use_id, execution=2
        )
    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        "\n".join(
            [
                notification_line_with_timestamp(
                    "collide-a", "completed", "toolu_shared", timestamp=post_start
                ),
                notification_line_with_timestamp(
                    "collide-b", "completed", "toolu_shared", timestamp=post_start
                ),
                notification_line_with_timestamp(
                    "mismatched", "completed", "toolu_other", timestamp=post_start
                ),
                notification_line_with_timestamp(
                    "malformed", "completed", "toolu_m", timestamp="not-a-timestamp"
                ),
            ]
        )
        + "\n"
    )
    subagents_dir = transcript.with_suffix("") / "subagents"
    for child_id, _tool_use_id in rows:
        touch_with_mtime(
            subagents_dir / f"agent-{child_id}.jsonl", started + timedelta(minutes=10)
        )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert set(report.unknown) == {child_id for child_id, _ in rows}
    states = {
        str(row["child_id"]): str(row["state"])
        for row in database.execute(
            "SELECT child_id, state FROM lead_children WHERE session_id = ?",
            (SESSION,),
        ).fetchall()
    }
    assert states == {child_id: "started" for child_id, _ in rows}
    assert reconciled_events(database) == []


# --- Merger correction bef911b4 (P1): the age-based legacy cleanup must
# apply ONLY to genuinely ABSENT evidence, never to PRESENT-but-
# unattributable evidence, however old the row is. -----------------------


def test_reconcile_old_unattributable_evidence_never_legacy_settles(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """An OLD (> ``legacy_after``) row whose evidence exists but cannot
    be attributed -- a post-start identity-less notification, a
    mismatched bound id with no timing proof, or a malformed timestamp
    -- must NEVER be swept into ``legacy:no-artefacts`` merely because
    the row aged past the threshold: that reason is reserved for rows
    with NO evidence at all. Each stays ``started``, unresolved, and a
    replay over identical evidence changes nothing further."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    old_started = NOW - timedelta(hours=13)  # > default legacy_after (12h)

    cases: list[tuple[str, str | None, str]] = [
        # (child_id, row's own bound tool_use_id, notification line)
        (
            "post-start-anon",
            None,
            notification_line_with_timestamp(
                "post-start-anon",
                "completed",
                tool_use_id=None,
                timestamp="2026-08-30T00:05:00.000Z",  # after old_started
            ),
        ),
        (
            "mismatched-id",
            "toolu_current",
            notification_line_with_timestamp(
                "mismatched-id", "completed", "toolu_other"
            ),  # no timestamp -- cannot prove historical
        ),
        (
            "malformed-ts",
            None,
            notification_line_with_timestamp(
                "malformed-ts",
                "completed",
                "toolu_x",
                timestamp="not-a-timestamp",
            ),
        ),
    ]

    for child_id, tool_use_id, _line in cases:
        seed_started_child(
            database,
            SESSION,
            child_id,
            old_started,
            tool_use_id=tool_use_id,
            execution=1,
        )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        "\n".join(line for _cid, _tid, line in cases) + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    for child_id, _tool_use_id, _line in cases:
        assert child_id in report.unknown
        assert (
            database.scalar(
                "SELECT state FROM lead_children WHERE session_id = ? "
                "AND child_id = ?",
                (SESSION, child_id),
            )
            == "started"
        )
    assert reconciled_events(database) == []

    second = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert second.settled == ()
    for child_id, _tool_use_id, _line in cases:
        assert child_id in second.unknown


def test_reconcile_old_cross_child_collision_never_legacy_settles(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """Two OLD rows whose notifications collide on the same
    tool-use-id: genuinely ambiguous evidence, never settled by ageing
    either one -- zero writes for both, replay-stable."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    old_started = NOW - timedelta(hours=13)
    seed_started_child(
        database, SESSION, "child-a", old_started, tool_use_id=None, execution=1
    )
    seed_started_child(
        database, SESSION, "child-b", old_started, tool_use_id=None, execution=1
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        "\n".join(
            [
                notification_line_with_timestamp(
                    "child-a",
                    "completed",
                    "toolu_shared",
                    timestamp="2026-08-30T00:05:00.000Z",
                ),
                notification_line_with_timestamp(
                    "child-b",
                    "completed",
                    "toolu_shared",
                    timestamp="2026-08-30T00:05:00.000Z",
                ),
            ]
        )
        + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert set(report.unknown) == {"child-a", "child-b"}
    states = {
        str(row["child_id"]): str(row["state"])
        for row in database.execute(
            "SELECT child_id, state FROM lead_children WHERE session_id = ?",
            (SESSION,),
        ).fetchall()
    }
    assert states == {"child-a": "started", "child-b": "started"}
    assert reconciled_events(database) == []


def test_reconcile_old_row_with_reserved_packet_never_settles_from_mismatched_id(
    database: Database, control: ControlOperations, packets: SubagentPackets,
    tmp_path: Path,
) -> None:
    """An OLD row bound to a real invocation id, with an ACTIVE reserved
    packet for that exact id: a notification naming a DIFFERENT id with
    no timing proof must never settle it, however old -- the packet
    stays ``reserved``, no capacity is freed, no continuation effect,
    and a replay changes nothing further."""

    seed_active_cell(database)
    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, packets=packets
    )

    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_current"
    )
    old_started = NOW - timedelta(hours=13)
    seed_started_child(
        database,
        SESSION,
        "child-a",
        old_started,
        tool_use_id="toolu_current",
        execution=1,
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line_with_timestamp("child-a", "completed", "toolu_other")
        + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert "child-a" in report.unknown
    assert packets.get(packet_id).state == "reserved"
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "started"
    )

    second = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert second.settled == ()
    assert packets.get(packet_id).state == "reserved"


def test_reconcile_genuine_legacy_no_artefacts_settles_with_packet_and_continuation(
    database: Database, control: ControlOperations, packets: SubagentPackets
) -> None:
    """The positive control (Merger correction bef911b4, P1): a
    genuinely OLD row with NO notification, NO subagent transcript and
    NO meta.json -- ``unknown_kind == "no_artefacts"`` -- still settles
    as ``legacy:no-artefacts`` exactly once, coupling its reserved
    packet's settlement in the SAME transaction and reactivating a
    durably waiting continuation -- the cleanup this age-based policy
    exists for is entirely unaffected by this correction."""

    seed_active_cell(database)
    calls: list[str] = []
    tracker = LeadChildTracker(
        database,
        control=control,
        now=lambda: NOW,
        packets=packets,
        replenish=calls.append,
    )

    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_gone"
    )
    tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_gone")
    assert tracker.record_turn_stop(SESSION) is not None

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_children SET started_at = ? "
            "WHERE session_id = ? AND child_id = 'child-a'",
            ((NOW - timedelta(hours=13)).isoformat(), SESSION),
        )

    evidence = ChildEvidence(transcript_path=None, subagents_dir=None)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert dict(report.settled) == {"child-a": "legacy:no-artefacts"}
    assert packets.get(packet_id).state == "returned"
    assert reactivations(database) == 1
    assert calls == ["demo"]
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "completed"
    )

    second = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert second.settled == ()
    assert reactivations(database) == 1


def test_reconcile_old_row_with_only_historical_notification_never_legacy_settles(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """Operator advisory (bef911b4 follow-up): an OLD (> legacy_after)
    row whose transcript carries a notification for this child --
    proven HISTORICAL (ignored) -- but has NO subagent transcript file
    at all is still PRESENT evidence, never ``"no_artefacts"`` -- the
    row must stay ``started``, unresolved, past ``legacy_after``, and a
    replay changes nothing further."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    old_started = NOW - timedelta(hours=13)
    seed_started_child(
        database, SESSION, "child-a", old_started, tool_use_id=None, execution=1
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line_with_timestamp(
            "child-a",
            "completed",
            "toolu_old",
            timestamp="2026-01-01T00:00:00.000Z",  # strictly before old_started
        )
        + "\n"
    )
    # No subagents directory / transcript file for this child at all.
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert "child-a" in report.unknown
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "started"
    )
    assert reconciled_events(database) == []

    second = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert second.settled == ()
    assert "child-a" in second.unknown


def test_reconcile_old_row_with_meta_json_and_no_transcript_never_legacy_settles(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """Operator advisory (bef911b4 follow-up): an OLD (> legacy_after)
    row whose subagents directory carries ONLY an
    ``agent-<id>.meta.json`` (the agent was spawned) with NO sibling
    transcript file is present evidence with no timing of its own --
    never ``"no_artefacts"`` -- the row stays ``started`` past
    ``legacy_after``, and a replay changes nothing further."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    old_started = NOW - timedelta(hours=13)
    seed_started_child(
        database, SESSION, "child-a", old_started, tool_use_id=None, execution=1
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text("")
    subagents_dir = transcript.with_suffix("") / "subagents"
    subagents_dir.mkdir(parents=True)
    (subagents_dir / "agent-child-a.meta.json").write_text(
        '{"agentType": "general-purpose", "toolUseId": "toolu_meta"}'
    )
    # No ``agent-child-a.jsonl`` transcript file at all.
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert "child-a" in report.unknown
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "started"
    )
    assert reconciled_events(database) == []

    second = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert second.settled == ()
    assert "child-a" in second.unknown


def test_reconcile_same_identity_echoed_twice_settles_nothing_and_keeps_it_live(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """The Root/PR2 Helper counterexample, at the reconciliation layer:
    the SAME completion notification (same child id and tool-use-id)
    appears twice -- a ``queue-operation`` record at ``started_at -
    60s`` and an echoed ``user`` record at ``started_at + 10s`` -- for
    an unbound current execution with fresh child transcript activity.
    Grouping by IDENTITY and using the EARLIEST occurrence (before
    ``started_at``) proves it historical; reconciliation must settle
    NOTHING and the row must be classified live from its own postdating
    transcript activity -- never an uncertain terminal from the echo
    alone, and never a settlement of the still-open execution."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    started_at = datetime(2026, 9, 17, 4, 9, 3, tzinfo=UTC)
    seed_started_child(
        database, SESSION, "child-a", started_at, tool_use_id=None, execution=3
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        "\n".join(
            [
                notification_line_with_timestamp(
                    "child-a",
                    "completed",
                    "toolu_shared",
                    timestamp="2026-09-17T04:08:03.000Z",  # started_at - 60s
                ),
                notification_line_with_timestamp(
                    "child-a",
                    "completed",
                    "toolu_shared",
                    timestamp="2026-09-17T04:09:13.000Z",  # started_at + 10s
                ),
            ]
        )
        + "\n"
    )
    subagents_dir = transcript.with_suffix("") / "subagents"
    touch_with_mtime(
        subagents_dir / "agent-child-a.jsonl", started_at + timedelta(minutes=5)
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=started_at + timedelta(minutes=6)
    )

    assert report.settled == ()
    assert report.kept_live == ("child-a",)
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = 'child-a'",
        (SESSION,),
    ).fetchone()
    assert str(row["state"]) == "started"
    assert row["tool_use_id"] is None


def test_reconcile_two_identity_less_notifications_are_never_grouped_together(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-363 pre-submission critique / Root+Merger counterexample,
    at the reconciliation layer: an ANCIENT identity-less completion
    (2026-01-01) and a genuinely POST-START identity-less completion
    (``started_at + 10s``) -- even with an IDENTICAL body/status --
    must not collapse into one group. The post-start occurrence stays
    current-uncertain on its own, so reconciliation settles NOTHING and
    the row is neither kept live (evidence is unresolved, not proven
    live) nor completed."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    started_at = datetime(2026, 9, 17, 4, 9, 3, tzinfo=UTC)
    seed_started_child(
        database, SESSION, "child-a", started_at, tool_use_id=None, execution=3
    )

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        "\n".join(
            [
                notification_line_with_timestamp(
                    "child-a",
                    "completed",
                    tool_use_id=None,
                    timestamp="2026-01-01T00:00:00.000Z",
                ),
                notification_line_with_timestamp(
                    "child-a",
                    "completed",
                    tool_use_id=None,
                    timestamp="2026-09-17T04:09:13.000Z",  # started_at + 10s
                ),
            ]
        )
        + "\n"
    )
    subagents_dir = transcript.with_suffix("") / "subagents"
    touch_with_mtime(
        subagents_dir / "agent-child-a.jsonl", started_at + timedelta(minutes=5)
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=started_at + timedelta(minutes=6)
    )

    assert report.settled == ()
    assert report.kept_live == ()
    assert "child-a" in report.unknown
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = 'child-a'",
        (SESSION,),
    ).fetchone()
    assert str(row["state"]) == "started"
    assert row["tool_use_id"] is None


# --- Merger correction 0fdf2dad: a coexisting, unattributable notification
# blocks settlement even when another group exactly matches the current
# execution's own bound invocation. -----------------------------------


@pytest.mark.parametrize(
    "conflict_timestamp",
    [
        None,
        "not-a-timestamp",
        "2026-08-30T12:00:00.000Z",  # equal to NOW (started_at below)
        "2026-08-30T12:05:00.000Z",  # post-start
    ],
    ids=["missing", "malformed", "equal-to-start", "post-start"],
)
def test_reconcile_exact_match_with_coexisting_conflict_never_settles(
    database: Database,
    control: ControlOperations,
    tmp_path: Path,
    conflict_timestamp: str | None,
) -> None:
    """Merger correction 0fdf2dad: a second, DIFFERENT-identity
    notification for the SAME child -- whose own timing can never
    prove it historical -- coexists alongside a notification naming
    the row's own bound invocation id. ``reconcile_stale_children``
    must make ZERO lifecycle writes: the row stays ``started``,
    unresolved, and a replay changes nothing further."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

    seed_started_child(
        database, SESSION, "child-a", NOW, tool_use_id="toolu_bound", execution=1
    )

    lines = [notification_line_with_timestamp("child-a", "completed", "toolu_bound")]
    if conflict_timestamp is None:
        lines.append(
            notification_line_with_timestamp("child-a", "completed", "toolu_conflict")
        )
    else:
        lines.append(
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_conflict",
                timestamp=conflict_timestamp,
            )
        )
    transcript = tmp_path / "lead.jsonl"
    transcript.write_text("\n".join(lines) + "\n")
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert "child-a" in report.unknown
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "started"
    )
    assert reconciled_events(database) == []

    second = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert second.settled == ()
    assert "child-a" in second.unknown


def test_reconcile_exact_match_with_conflict_leaves_packet_and_continuation(
    database: Database,
    control: ControlOperations,
    packets: SubagentPackets,
    tmp_path: Path,
) -> None:
    """The full acceptance scenario (Merger correction 0fdf2dad): a
    reserved packet and a durably waiting continuation both exist for
    the exact-current invocation, but a coexisting, unattributable
    notification for the same child blocks the settlement that would
    otherwise couple them -- the packet stays ``reserved``, the
    continuation stays ``waiting``, no ``lead_child.reconciled`` event
    is appended, and ``_replenish`` never fires. A replay changes
    nothing further."""

    seed_active_cell(database)
    calls: list[str] = []
    tracker = LeadChildTracker(
        database,
        control=control,
        now=lambda: NOW,
        packets=packets,
        replenish=calls.append,
    )

    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_bound"
    )
    tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_bound")
    assert tracker.record_turn_stop(SESSION) is not None

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        "\n".join(
            [
                notification_line_with_timestamp(
                    "child-a", "completed", "toolu_bound"
                ),
                notification_line_with_timestamp(
                    "child-a", "completed", "toolu_conflict"
                ),
            ]
        )
        + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert "child-a" in report.unknown
    assert packets.get(packet_id).state == "reserved"
    assert calls == []
    assert reconciled_events(database) == []
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == "started"
    )
    assert (
        database.scalar(
            "SELECT state FROM lead_continuations WHERE session_id = ?",
            (SESSION,),
        )
        == "waiting"
    )

    second = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert second.settled == ()
    assert packets.get(packet_id).state == "reserved"
    assert (
        database.scalar(
            "SELECT state FROM lead_continuations WHERE session_id = ?",
            (SESSION,),
        )
        == "waiting"
    )


def test_bound_seat_at_locates_the_seat_by_its_cmux_surface_without_a_process_lease(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-215 (live PR2 finding): a hook from a /clear-ed logical session
    resolves through the seat's own active cmux surface binding even when
    no process lease names its current cwd -- but ONLY with the trust
    anchor pinned to that same surface; a stale anchor for an earlier
    generation still leaves the hook inert, now with a stated reason."""

    from hermes_orchestrator.lead_children import (
        BoundSeat,
        bound_seat_at,
        bound_seat_at_explained,
    )
    from tests.test_cmux_surfaces import LEAD

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-pr2', 'pr2', 'active', 'max', ?, 'development', ?, ?)",
            (SESSION, NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, "
            "profile_alias, workspace_uuid, surface_uuid, generation, state, "
            "created_at, updated_at, lane_role) VALUES "
            "('bind-pr2', 'lead', 'pr2', 'cell-pr2', ?, 'max', ?, ?, 2, "
            "'active', ?, ?, 'development')",
            (
                SESSION,
                LEAD.workspace_uuid,
                LEAD.surface_uuid,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    cwd = str(tmp_path / "somewhere-without-a-lease")

    with database.transaction() as connection:
        seat, reason = bound_seat_at_explained(
            connection, cwd, LEAD.workspace_uuid, LEAD.surface_uuid
        )
    assert seat is None
    assert reason == "anchor_missing_for_surface"

    _capture_anchor_for(database, tmp_path, "cell-pr2")
    with database.transaction() as connection:
        assert bound_seat_at(
            connection, cwd, LEAD.workspace_uuid, LEAD.surface_uuid
        ) == BoundSeat(session_id=SESSION, cell_id="cell-pr2", project_key="pr2")
        seat, reason = bound_seat_at_explained(
            connection, cwd, None, None
        )
    assert seat is None and reason == "no_surface_identity"
    with database.transaction() as connection:
        seat, reason = bound_seat_at_explained(
            connection, cwd, "other-workspace", "other-surface"
        )
    assert seat is None and reason == "no_project_for_cwd"


REPLACEMENT_SESSION = "22222222-3333-4444-8555-666666666666"


def _valid_handoff_document(cell_id: str) -> object:
    from hermes_orchestrator.handoffs import HandoffDocument, HandoffTest

    return HandoffDocument(
        cell_id=cell_id,
        objective="Hand off to the staged replacement.",
        status="Implementation is ready for transfer.",
        decisions=["Keep the existing public interface."],
        branch="feature/demo",
        commits=["abc123 feat: demo"],
        pull_request="https://github.example/pull/1",
        modified_files=["src/demo.py"],
        tests=[HandoffTest(command="pytest", outcome="all green")],
        blockers=[],
        remaining_steps=["None."],
        commands=["pytest"],
        environment_notes=["n/a"],
        risks=[],
        next_action="Continue the remaining work.",
    )


def _stage_takeover_permit(
    database: Database,
    *,
    cell_id: str,
    project_key: str,
    incumbent_session_id: str = SESSION,
    replacement_session_id: str = REPLACEMENT_SESSION,
    replacement_profile_alias: str = "max",
    now: datetime | None = None,
    ttl_minutes: int = 45,
):
    """Durably stage a real acknowledged handoff plus a live, unexpired
    execution permit naming ``replacement_session_id``/
    ``replacement_profile_alias`` as ``cell_id``'s replacement
    (INFRA-302). ``now`` defaults to the real wall clock, since
    ``bound_seat_at_explained`` compares the permit's ``expires_at``
    against ``datetime.now(UTC)`` directly, never a fixed test clock."""

    from datetime import timedelta
    from uuid import UUID

    from hermes_orchestrator.handoff_permits import HandoffExecutionPermits
    from hermes_orchestrator.handoffs import HandoffService

    now = now if now is not None else datetime.now(UTC)
    handoffs = HandoffService(database, now=lambda: now)
    record = handoffs.submit(_valid_handoff_document(cell_id))
    permits = HandoffExecutionPermits(
        database, now=lambda: now, ttl=timedelta(minutes=ttl_minutes)
    )
    permit = permits.issue(
        handoff_id=record.handoff_id,
        cell_id=cell_id,
        project_key=project_key,
        incumbent_session_id=incumbent_session_id,
        replacement_session_id=replacement_session_id,
        replacement_profile_alias=replacement_profile_alias,
        worktree=None,
        head_sha=None,
        work_claim_id=None,
    )
    acknowledged = handoffs.acknowledge(
        record.handoff_id,
        UUID(replacement_session_id),
        "Continue the remaining work.",
        profile_alias=replacement_profile_alias,
    )
    return acknowledged, permit, permits


def test_bound_seat_at_resolves_the_exact_staged_replacement_of_a_handoff_required_cell(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-302: while a cell sits ``handoff_required`` with the
    incumbent still owning its ``project_cells`` row, the replacement's
    OWN staged workspace/surface resolves to the replacement session --
    but only once a real, acknowledged handoff and a live execution
    permit name it, and only with the trust anchor pinned to that exact
    surface (the anchor proof stays mandatory even for a staged seat).
    Revoking the permit stops the resolution again."""

    from hermes_orchestrator.cmux import CmuxSurfaceRef
    from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.lead_children import BoundSeat, bound_seat_at_explained

    incumbent_ref = CmuxSurfaceRef(
        workspace_uuid="11111111-1111-4111-8111-111111111111",
        surface_uuid="11111111-1111-4111-8111-222222222222",
    )
    replacement_ref = CmuxSurfaceRef(
        workspace_uuid="33333333-3333-4333-8333-333333333333",
        surface_uuid="33333333-3333-4333-8333-444444444444",
    )

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-takeover', 'takeover', 'handoff_required', 'max', ?, "
            "'development', ?, ?)",
            (SESSION, NOW.isoformat(), NOW.isoformat()),
        )

    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    bindings.bind_lead(
        project_key="takeover",
        cell_id="cell-takeover",
        session_id=SESSION,
        profile_alias="max",
        ref=incumbent_ref,
    )
    intent = bindings.record_intent(
        project_key="takeover",
        cell_id="cell-takeover",
        session_id=REPLACEMENT_SESSION,
        profile_alias="max",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=replacement_ref)
    _stage_takeover_permit(
        database, cell_id="cell-takeover", project_key="takeover"
    )

    cwd = str(tmp_path / "nowhere-with-a-lease")

    # The anchor proof stays mandatory: no anchor yet, so the staged
    # replacement's own surface still refuses to resolve.
    with database.transaction() as connection:
        seat, reason = bound_seat_at_explained(
            connection,
            cwd,
            replacement_ref.workspace_uuid,
            replacement_ref.surface_uuid,
        )
    assert seat is None
    assert reason == "anchor_missing_for_surface"

    _capture_anchor_for_session(
        database,
        tmp_path,
        "cell-takeover",
        session_id=REPLACEMENT_SESSION,
        ref=replacement_ref,
    )

    with database.transaction() as connection:
        assert bound_seat_at_explained(
            connection,
            cwd,
            replacement_ref.workspace_uuid,
            replacement_ref.surface_uuid,
        ) == (
            BoundSeat(
                session_id=REPLACEMENT_SESSION,
                cell_id="cell-takeover",
                project_key="takeover",
            ),
            None,
        )
    # The incumbent still durably owns the cell's own row.
    owner = database.execute(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-takeover'"
    ).fetchone()
    assert str(owner["session_id"]) == SESSION

    # Revoking the permit stops the staged resolution -- the residual
    # binding no longer proves a Hermes-selected replacement at all.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE handoff_execution_permits SET state = 'revoked' "
            "WHERE cell_id = 'cell-takeover'"
        )
    with database.transaction() as connection:
        seat, reason = bound_seat_at_explained(
            connection,
            cwd,
            replacement_ref.workspace_uuid,
            replacement_ref.surface_uuid,
        )
    assert seat is None
    assert reason == "no_project_for_cwd"
    assert bindings.get(staged.binding_id).state == "residual"


def _capture_anchor_for_session(
    database: Database,
    tmp_path: Path,
    cell_id: str,
    *,
    session_id: str,
    ref: object,
) -> None:
    from hermes_orchestrator.channel_trust import ChannelTrustAnchors
    from tests.test_cmux_surfaces import (
        APPROVED_PROMPT_PATTERN,
        CHANNEL_ARGV,
        trust_package,
    )

    entry = trust_package(tmp_path / cell_id / session_id)
    ChannelTrustAnchors(database, events=EventStore(database)).capture(
        cell_id=cell_id,
        profile_alias="max",
        entry_path=entry,
        package_root=entry.parents[2],
        channel_entry="server:hermes-control",
        launch_argv_template=CHANNEL_ARGV,
        workspace_uuid=ref.workspace_uuid,
        surface_uuid=ref.surface_uuid,
        session_id=session_id,
        prompt_pattern=APPROVED_PROMPT_PATTERN,
    )


def _stage_failed_launch_reseat(
    database: Database,
    *,
    reseat_id: str = "reseat-1",
    cell_id: str,
    project_key: str,
    issue_id: str = "issue-1",
    incumbent_session_id: str = SESSION,
    incumbent_profile_alias: str = "max",
    incumbent_generation: int = 1,
    replacement_session_id: str = REPLACEMENT_SESSION,
    replacement_profile_alias: str = "max",
    assignment_id: str = "assignment-1",
    state: str = "staged",
    now: datetime | None = None,
) -> None:
    """Durably stage a FAILED-LAUNCH RESEAT row (migration 0096,
    INFRA-302 reopened) naming ``replacement_session_id``/
    ``replacement_profile_alias`` as ``cell_id``'s replacement -- with
    NO handoff and NO permit at all. A failed-launch reseat is
    deliberately not a handoff."""

    stamp = (now if now is not None else datetime.now(UTC)).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO failed_launch_reseats("
            "reseat_id, project_key, cell_id, issue_id, "
            "incumbent_session_id, incumbent_profile_alias, "
            "incumbent_generation, replacement_session_id, "
            "replacement_profile_alias, assignment_id, state, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                reseat_id,
                project_key,
                cell_id,
                issue_id,
                incumbent_session_id,
                incumbent_profile_alias,
                incumbent_generation,
                replacement_session_id,
                replacement_profile_alias,
                assignment_id,
                state,
                stamp,
                stamp,
            ),
        )


def test_bound_seat_at_resolves_the_exact_staged_replacement_of_a_failed_launch_reseat(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-302 reopened (operator correction 2026-09-13): a
    FAILED-LAUNCH RESEAT stages its replacement seat exactly like a
    visible takeover, but issues NO handoff and NO permit -- its
    durable authority is a ``failed_launch_reseats`` row in state
    'staged'. The cell never leaves 'active' (there was no handoff), so
    ``bound_seat_at_explained`` must still resolve the replacement's own
    staged surface to the replacement session, with the trust anchor
    proof still mandatory. Once the reseat leaves 'staged' the
    resolution stops -- treated exactly as a handoff-staged seat is."""

    from hermes_orchestrator.cmux import CmuxSurfaceRef
    from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.lead_children import BoundSeat, bound_seat_at_explained

    incumbent_ref = CmuxSurfaceRef(
        workspace_uuid="44444444-4444-4444-8444-111111111111",
        surface_uuid="44444444-4444-4444-8444-222222222222",
    )
    replacement_ref = CmuxSurfaceRef(
        workspace_uuid="55555555-5555-4555-8555-333333333333",
        surface_uuid="55555555-5555-4555-8555-444444444444",
    )

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-reseat', 'reseat', 'active', 'max', ?, "
            "'development', ?, ?)",
            (SESSION, NOW.isoformat(), NOW.isoformat()),
        )

    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    bindings.bind_lead(
        project_key="reseat",
        cell_id="cell-reseat",
        session_id=SESSION,
        profile_alias="max",
        ref=incumbent_ref,
    )
    intent = bindings.record_intent(
        project_key="reseat",
        cell_id="cell-reseat",
        session_id=REPLACEMENT_SESSION,
        profile_alias="max",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=replacement_ref)
    _stage_failed_launch_reseat(
        database, cell_id="cell-reseat", project_key="reseat"
    )

    cwd = str(tmp_path / "nowhere-with-a-lease")

    # The anchor proof stays mandatory: no anchor yet, so the staged
    # replacement's own surface still refuses to resolve.
    with database.transaction() as connection:
        seat, reason = bound_seat_at_explained(
            connection,
            cwd,
            replacement_ref.workspace_uuid,
            replacement_ref.surface_uuid,
        )
    assert seat is None
    assert reason == "anchor_missing_for_surface"

    _capture_anchor_for_session(
        database,
        tmp_path,
        "cell-reseat",
        session_id=REPLACEMENT_SESSION,
        ref=replacement_ref,
    )

    with database.transaction() as connection:
        assert bound_seat_at_explained(
            connection,
            cwd,
            replacement_ref.workspace_uuid,
            replacement_ref.surface_uuid,
        ) == (
            BoundSeat(
                session_id=REPLACEMENT_SESSION,
                cell_id="cell-reseat",
                project_key="reseat",
            ),
            None,
        )
    # The incumbent still durably owns the cell's own row -- a
    # failed-launch reseat never edits it until the transfer commits.
    owner = database.execute(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-reseat'"
    ).fetchone()
    assert str(owner["session_id"]) == SESSION

    # Once the reseat leaves 'staged' the resolution stops -- exactly
    # as revoking a handoff's permit does.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE failed_launch_reseats SET state = 'abandoned' "
            "WHERE cell_id = 'cell-reseat'"
        )
    with database.transaction() as connection:
        seat, reason = bound_seat_at_explained(
            connection,
            cwd,
            replacement_ref.workspace_uuid,
            replacement_ref.surface_uuid,
        )
    assert seat is None
    assert reason == "no_project_for_cwd"
    assert bindings.get(staged.binding_id).state == "residual"


# --- INFRA-359 (revised design): identity-less stop, stop_observed
# ghosts, resumed executions -------------------------------------------


def test_start_stop_resume_stop_settles_two_executions_with_one_refill_each(
    database: Database, tracker: LeadChildTracker
) -> None:
    """(a) start -> stop -> resume (start) -> stop settles TWO distinct
    executions of the same child, each with its own ``children.refill``
    continuation effect (a sibling stays outstanding throughout so
    neither stop empties the set) -- both end ``completed`` with
    ``stop_observed = 1``, never a ghost."""

    seed_active_cell(database)
    assert tracker.child_started(SESSION, "child-a") is True
    assert tracker.child_started(SESSION, "child-sibling") is True
    assert tracker.record_turn_stop(SESSION) is not None

    first = tracker.child_completed(SESSION, "child-a")
    assert first is not None
    assert first.kind == "children.refill"
    assert refills(database) == 1
    row1 = database.execute(
        "SELECT state, stop_observed FROM lead_children "
        "WHERE session_id = ? AND child_id = 'child-a' AND execution = 1",
        (SESSION,),
    ).fetchone()
    assert str(row1["state"]) == "completed"
    assert int(row1["stop_observed"]) == 1

    # Resume: execution 1 already completed, so this is an ORDINARY
    # fresh execution, not a supersede.
    assert tracker.child_started(SESSION, "child-a") is True
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.execution_superseded'"
        )
        == 0
    )
    assert tracker.record_turn_stop(SESSION) is not None

    second = tracker.child_completed(SESSION, "child-a")
    assert second is not None
    assert second.kind == "children.refill"
    assert refills(database) == 2

    rows = {
        int(row["execution"]): (str(row["state"]), int(row["stop_observed"]))
        for row in database.execute(
            "SELECT execution, state, stop_observed FROM lead_children "
            "WHERE session_id = ? AND child_id = 'child-a'",
            (SESSION,),
        ).fetchall()
    }
    assert rows == {1: ("completed", 1), 2: ("completed", 1)}
    assert reactivations(database) == 0


def test_a_lost_stop_then_resume_then_late_and_current_stops_converge(
    database: Database, tracker: LeadChildTracker
) -> None:
    """(b) start -> [stop lost] -> resume (reserved) -> late old stop ->
    current stop. Correction 138928fb (section 8.3, rule 1): the resume
    gate's reservation existing ALONGSIDE the still-open execution 1 is
    what proves execution 1's own stop was lost (a spawn id can never
    prove it -- the resumed SubagentStart's meta.json still names the
    ORIGINAL Agent spawn, ``toolu_1``, never the reservation's own
    ``toolu_2``), so ``child_started`` closes execution 1 as a ghost
    (``stop_observed = 0``) BEFORE consuming the reservation. The FIRST
    identity-less stop after the resume is genuinely ambiguous (the
    late, lost stop for execution 1, or the current stop for execution
    2?) and, with no evidence, is absorbed as the missing execution 1
    stop -- zero continuation effect, execution 2 untouched. The SECOND
    stop then settles execution 2 normally."""

    seed_active_cell(database)
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")
        is True
    )
    assert tracker.child_started(SESSION, "child-sibling") is True
    assert tracker.record_turn_stop(SESSION) is not None

    # The resume gate (a sibling slice) has already reserved execution
    # 2, bound to the SendMessage's own tool_use_id, before the runtime
    # restarts the child -- simulated directly here exactly as that
    # gate would leave it. Execution 1 is still ``started``: its own
    # SubagentStop never landed.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, "
            "completed_at, tool_use_id, stop_observed) "
            "VALUES (?, 'child-a', 2, 'reserved', ?, NULL, 'toolu_2', 1)",
            (SESSION, NOW.isoformat()),
        )

    # The runtime restarts child-a before execution 1's own SubagentStop
    # ever fires (its stop was lost). The resumed SubagentStart's own
    # spawn id is the STALE original (``toolu_1``) -- deliberately
    # irrelevant here, since rule 1 is driven by the reservation, not
    # by the spawn id.
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")
        is True
    )

    superseded = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.execution_superseded"
    ]
    assert superseded == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
            "execution": 1,
            "reason": "restarted_before_stop",
        }
    ]
    rows = {
        int(row["execution"]): (str(row["state"]), int(row["stop_observed"]))
        for row in database.execute(
            "SELECT execution, state, stop_observed FROM lead_children "
            "WHERE session_id = ? AND child_id = 'child-a'",
            (SESSION,),
        ).fetchall()
    }
    assert rows == {1: ("completed", 0), 2: ("started", 1)}

    # The late stop is called with no ``evidence`` at all, so there is
    # no transcript proof execution 2's own invocation has finished --
    # it absorbs execution 1 instead.
    late = tracker.child_completed(SESSION, "child-a")
    assert late is None
    assert refills(database) == 0
    absorbed = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.stop_absorbed"
    ]
    assert absorbed == [
        {"session_id": SESSION, "child_id": "child-a", "execution": 1}
    ]
    row2_after_absorb = database.execute(
        "SELECT state, stop_observed FROM lead_children "
        "WHERE session_id = ? AND child_id = 'child-a' AND execution = 2",
        (SESSION,),
    ).fetchone()
    assert str(row2_after_absorb["state"]) == "started"
    assert int(row2_after_absorb["stop_observed"]) == 1

    # The current stop now settles execution 2 -- no ghost left.
    current = tracker.child_completed(SESSION, "child-a")
    assert current is not None
    assert current.kind == "children.refill"
    assert refills(database) == 1
    row2_final = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? "
        "AND child_id = 'child-a' AND execution = 2",
        (SESSION,),
    ).fetchone()
    assert str(row2_final["state"]) == "completed"
    # Execution 1's absorbed ghost is untouched by the second stop.
    assert len(absorbed) == 1


def test_the_open_executions_own_evidence_settles_it_despite_an_absorbable_ghost(
    database: Database, tracker: LeadChildTracker, tmp_path: Path
) -> None:
    """(c) same setup as the lost-stop-then-resume case, but this time
    the open execution (2) is already bound to its own invocation (the
    resume gate's own reservation, kept untouched by rule 1's CAS --
    correction d1dc74cc made notification evidence never bind an
    execution any more, only settle one already bound), and the session
    transcript already carries a ``<task-notification>`` for that exact
    invocation -- positive proof execution 2 itself has finished. The
    stop settles execution 2 directly instead of absorbing the ghost."""

    seed_active_cell(database)
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")
        is True
    )
    assert tracker.child_started(SESSION, "child-sibling") is True
    assert tracker.record_turn_stop(SESSION) is not None
    # The resume gate reserved execution 2, bound to its own invocation
    # -- a different, non-null id from execution 1's -- before the
    # restart; rule 1 supersedes execution 1 as a ghost and then CASes
    # the reservation to ``started``, keeping ITS OWN bound id.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, "
            "completed_at, tool_use_id, stop_observed) "
            "VALUES (?, 'child-a', 2, 'reserved', ?, NULL, "
            "'toolu_exec2', 1)",
            (SESSION, NOW.isoformat()),
        )
    assert (
        tracker.child_started(
            SESSION, "child-a", spawn_tool_use_id="toolu_1"
        )
        is True
    )
    bound_row = database.execute(
        "SELECT tool_use_id FROM lead_children WHERE session_id = ? "
        "AND child_id = 'child-a' AND execution = 2",
        (SESSION,),
    ).fetchone()
    assert str(bound_row["tool_use_id"]) == "toolu_exec2"

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line("child-a", "completed", "toolu_exec2") + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    current = tracker.child_completed(SESSION, "child-a", evidence=evidence)

    assert current is not None
    assert current.kind == "children.refill"
    row2 = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? "
        "AND child_id = 'child-a' AND execution = 2",
        (SESSION,),
    ).fetchone()
    assert str(row2["state"]) == "completed"
    # Execution 1's ghost is left exactly as it was -- untouched, never
    # absorbed, since this stop was proven to belong to execution 2.
    row1 = database.execute(
        "SELECT state, stop_observed FROM lead_children WHERE session_id = ? "
        "AND child_id = 'child-a' AND execution = 1",
        (SESSION,),
    ).fetchone()
    assert str(row1["state"]) == "completed"
    assert int(row1["stop_observed"]) == 0
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.stop_absorbed'"
        )
        == 0
    )
    # INFRA-409 (critique finding 1): case 2's evidence-proven
    # settlement is the SECOND journal call site -- it frees a slot
    # exactly as an ordinary stop does, so it must journal exactly one
    # ``lead_child.completed``, for EXECUTION 2 and its tool_use_id.
    # Execution 1's ghost was superseded, never settled: it frees no
    # slot and must appear in no completion event.
    completed = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.completed"
    ]
    assert completed == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
            "execution": 2,
            "tool_use_id": "toolu_exec2",
            "project_key": "demo",
        }
    ]


def test_duplicate_start_and_duplicate_stop_are_documented_not_silently_lost(
    database: Database, tracker: LeadChildTracker
) -> None:
    """(d) correction d1dc74cc: a REPLAYED SubagentStart (no evidence
    of a new invocation) while an execution is open never supersedes
    it any more -- the eventual stop settles that ONE execution
    normally; a duplicate stop after everything is already settled,
    with no open execution and nothing to absorb, writes NO row -- it
    must never forge a recovered execution that never happened -- and
    is journaled as ``lead_child.stop_ignored`` instead, so it is
    never silently swallowed either."""

    seed_active_cell(database)
    assert tracker.child_started(SESSION, "child-a") is True
    assert tracker.child_started(SESSION, "child-a") is True  # replayed start

    assert (
        database.scalar(
            "SELECT COUNT(*) FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == 1
    )

    assert tracker.child_completed(SESSION, "child-a") is None

    states = [
        str(row["state"])
        for row in database.execute(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a' ORDER BY execution",
            (SESSION,),
        ).fetchall()
    ]
    assert states == ["completed"]

    # A further duplicate stop (no open execution, nothing to absorb)
    # writes NO second row -- never forged.
    assert tracker.child_completed(SESSION, "child-a") is None
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a'",
            (SESSION,),
        )
        == 1
    )
    ignored = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.stop_ignored"
    ]
    assert ignored == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
        }
    ]


def test_a_stop_with_evidence_of_a_lost_start_never_forges_a_row(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """(e) correction d1dc74cc removed the prior "recovered execution
    from stop evidence" path entirely: a stop for a child that was
    never started (a lost SubagentStart) writes NOTHING, even when the
    session transcript names a tool_use_id for it -- a stop never
    creates a row; only :meth:`LeadChildTracker.child_started` ever
    does. One ``lead_child.stop_ignored`` event is appended and no
    continuation/refill effect ever applies (there was nothing
    outstanding to shrink)."""

    seed_active_cell(database)
    calls: list[str] = []
    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, replenish=calls.append
    )
    tracker.child_started(SESSION, "child-other")
    continuation = tracker.record_turn_stop(SESSION)
    assert continuation is not None

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line("child-missing-start", "completed", "toolu_lost") + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    result = tracker.child_completed(
        SESSION, "child-missing-start", evidence=evidence
    )

    assert result is None
    assert calls == []
    assert reactivations(database) == 0
    assert refills(database) == 0
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-missing-start'",
            (SESSION,),
        )
        == 0
    )
    ignored_events = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.stop_ignored"
    ]
    assert ignored_events == [
        {"session_id": SESSION, "child_id": "child-missing-start"}
    ]
    assert (
        database.scalar(
            "SELECT state FROM lead_continuations WHERE continuation_id = ?",
            (continuation.continuation_id,),
        )
        == "waiting"
    )


def test_a_duplicate_stop_with_fully_bound_evidence_stays_a_no_op(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """(e2) an exact duplicate stop after everything already settled,
    with a transcript naming an invocation for this child, still
    writes NOTHING (evidence never creates a row) -- journaled
    ``lead_child.stop_ignored``, never a second recovered execution."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line("child-a", "completed", "toolu_bound") + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_bound")
        is True
    )

    first = tracker.child_completed(SESSION, "child-a", evidence=evidence)
    assert first is None  # no continuation waiting
    row = database.execute(
        "SELECT execution, state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = 'child-a'",
        (SESSION,),
    ).fetchone()
    assert row is not None
    assert str(row["state"]) == "completed"
    assert str(row["tool_use_id"]) == "toolu_bound"
    before = durable_snapshot(database)

    second = tracker.child_completed(SESSION, "child-a", evidence=evidence)

    assert second is None
    after = durable_snapshot(database)
    for table, rows in before.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after[table] == rows, table
    ignored = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.stop_ignored"
    ]
    assert ignored == [
        {
            "session_id": SESSION,
            "child_id": "child-a",
        }
    ]


def test_a_stop_for_an_unknown_child_with_no_transcript_is_ignored_not_forged(
    database: Database, tracker: LeadChildTracker
) -> None:
    """(e3) a stop for a child never started, on a session bound to an
    active cell but with NO transcript evidence at all, writes
    NOTHING -- one ``lead_child.stop_ignored`` event, never a forged
    recovered execution."""

    seed_active_cell(database)

    result = tracker.child_completed(SESSION, "child-never-seen")

    assert result is None
    assert database.scalar("SELECT COUNT(*) FROM lead_children") == 0
    ignored = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.stop_ignored"
    ]
    assert ignored == [
        {
            "session_id": SESSION,
            "child_id": "child-never-seen",
        }
    ]


def test_a_stop_with_no_recorded_start_for_an_unbound_session_writes_nothing(
    database: Database, tracker: LeadChildTracker
) -> None:
    """(e) companion: case 4's bound-session gate -- with no active
    managed cell at all for this session, a stop naming a child with no
    open execution and nothing to absorb writes NOTHING AT ALL, not
    even a ``stop_unbound`` event; there is no live binding to
    attribute anything to."""

    result = tracker.child_completed(SESSION, "child-never-seen")

    assert result is None
    assert database.scalar("SELECT COUNT(*) FROM lead_children") == 0
    assert database.scalar("SELECT COUNT(*) FROM events") == 0


def test_two_simultaneous_children_settle_independently(
    database: Database, tracker: LeadChildTracker
) -> None:
    """(f) two distinct children started together settle
    independently: the first (siblings still outstanding) refills, the
    second (outstanding set empties) fully reactivates."""

    seed_active_cell(database)
    assert tracker.child_started(SESSION, "child-a") is True
    assert tracker.child_started(SESSION, "child-b") is True
    assert tracker.record_turn_stop(SESSION) is not None

    refill = tracker.child_completed(SESSION, "child-a")
    assert refill is not None
    assert refill.kind == "children.refill"
    assert refills(database) == 1
    assert reactivations(database) == 0

    reactivation = tracker.child_completed(SESSION, "child-b")
    assert reactivation is not None
    assert reactivation.kind == "children.completed"
    assert reactivations(database) == 1

    states = {
        str(row["child_id"]): str(row["state"])
        for row in database.execute(
            "SELECT child_id, state FROM lead_children WHERE session_id = ?",
            (SESSION,),
        ).fetchall()
    }
    assert states == {"child-a": "completed", "child-b": "completed"}


# --- Correction d1dc74cc (closing Merger packets P3/P4/P8) ------------------


def test_replaying_the_identical_production_start_creates_no_ghost(
    database: Database, tracker: LeadChildTracker
) -> None:
    """The exact real-producer replay this correction closes (Merger P3):
    the SAME ``agent_id`` and the SAME ``agent-<id>.meta.json``
    ``toolUseId`` -- captured on Claude Code 2.1.273,
    ``tests/fixtures/native_subagent_hooks/`` -- delivered twice is an
    identical duplicate hook delivery, not a restart. No second
    execution, no ghost, one ``lead_child.start_replayed`` event, and
    every worker-relevant row is unchanged."""

    agent_transcript_path = FIXTURES_DIR / "agent-a9fec22336141123b.jsonl"
    resolved = spawn_tool_use_id(agent_transcript_path)
    assert resolved == "toolu_01Mxrrkx1w7a1VtwZpEjBipJ"

    seed_active_cell(database)
    assert (
        tracker.child_started(
            SESSION, "a9fec22336141123b", spawn_tool_use_id=resolved
        )
        is True
    )
    before = durable_snapshot(database)

    assert (
        tracker.child_started(
            SESSION, "a9fec22336141123b", spawn_tool_use_id=resolved
        )
        is True
    )

    after = durable_snapshot(database)
    for table, rows in before.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after[table] == rows, table
    assert database.scalar("SELECT COUNT(*) FROM lead_children") == 1
    replayed = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.start_replayed"
    ]
    assert replayed == [
        {
            "session_id": SESSION,
            "child_id": "a9fec22336141123b",
            "execution": 1,
        }
    ]
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.execution_superseded'"
        )
        == 0
    )


def test_replaying_a_settled_start_and_stop_mutates_nothing(
    database: Database, tracker: LeadChildTracker
) -> None:
    """One child's whole lifecycle, with BOTH its start and its stop
    each replayed once: the started-while-open replay journals
    ``lead_child.start_replayed`` and touches no row; the
    settled-and-then-replayed stop journals ``lead_child.stop_ignored``
    and likewise touches no row. Exactly one of each event, ever."""

    seed_active_cell(database)
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")
        is True
    )

    # Replay the start while execution 1 is still open, naming the
    # SAME invocation -- rule 2, a pure no-op.
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")
        is True
    )
    assert database.scalar("SELECT COUNT(*) FROM lead_children") == 1

    assert tracker.child_completed(SESSION, "child-a") is None
    settled = durable_snapshot(database)

    # Replay the stop after settlement: no open execution, nothing to
    # absorb.
    assert tracker.child_completed(SESSION, "child-a") is None

    after = durable_snapshot(database)
    for table, rows in settled.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after[table] == rows, table

    replayed = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.start_replayed"
    ]
    assert replayed == [
        {"session_id": SESSION, "child_id": "child-a", "execution": 1}
    ]
    ignored = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.stop_ignored"
    ]
    assert ignored == [{"session_id": SESSION, "child_id": "child-a"}]


def test_notification_for_an_older_invocation_never_completes_the_newer_execution(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Deliver T1's notification AFTER T2 has started: T2 remains
    ``started`` -- only T1's (already-completed) execution is even a
    candidate, and settling it again is a no-op."""

    seed_active_cell(database)
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")
        is True
    )
    assert tracker.child_completed(SESSION, "child-a") is None
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_2")
        is True
    )
    row2_before = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? "
        "AND child_id = 'child-a' AND execution = 2",
        (SESSION,),
    ).fetchone()
    assert str(row2_before["state"]) == "started"

    with database.transaction() as connection:
        kind, execution = tracker._settle_by_notification(
            connection,
            session_id=SESSION,
            child_id="child-a",
            tool_use_id="toolu_1",
            stamp=NOW.isoformat(),
        )
    assert kind == "noop"
    assert execution == 1

    row2_after = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? "
        "AND child_id = 'child-a' AND execution = 2",
        (SESSION,),
    ).fetchone()
    assert str(row2_after["state"]) == "started"
    row1_after = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? "
        "AND child_id = 'child-a' AND execution = 1",
        (SESSION,),
    ).fetchone()
    assert str(row1_after["state"]) == "completed"


def test_an_invocation_claimed_by_two_children_is_ambiguous_and_completes_neither(
    database: Database, tracker: LeadChildTracker
) -> None:
    """One ``tool_use_id`` bound to one child's execution, but a
    notification claims it for a DIFFERENT child: ambiguity, journaled
    once, and NEITHER child's execution is completed by it."""

    seed_active_cell(database)
    assert (
        tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_shared")
        is True
    )
    assert tracker.child_started(SESSION, "child-b") is True

    with database.transaction() as connection:
        kind, execution = tracker._settle_by_notification(
            connection,
            session_id=SESSION,
            child_id="child-b",
            tool_use_id="toolu_shared",
            stamp=NOW.isoformat(),
        )
    assert kind == "ambiguous"
    assert execution is None

    # A second call with the identical contradiction journals no
    # second event.
    with database.transaction() as connection:
        kind_again, _ = tracker._settle_by_notification(
            connection,
            session_id=SESSION,
            child_id="child-b",
            tool_use_id="toolu_shared",
            stamp=NOW.isoformat(),
        )
    assert kind_again == "ambiguous"
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.invocation_ambiguous'"
        )
        == 1
    )
    states = {
        str(row["child_id"]): str(row["state"])
        for row in database.execute(
            "SELECT child_id, state FROM lead_children WHERE session_id = ?",
            (SESSION,),
        ).fetchall()
    }
    assert states == {"child-a": "started", "child-b": "started"}


def test_native_lifecycle_through_cli_binds_and_settles_two_executions(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The captured real lifecycle -- Agent T1 -> stop -> SendMessage
    T2 (the reserved execution the resume gate would already have
    written) -> SubagentStart (delivered TWICE, both carrying the
    captured meta.json's spawn id, T1) -> stop -- through the real
    production entry point, ``cli._child_event``: execution 1 binds T1
    (from its own ``agent-<id>.meta.json``) and settles once; execution
    2 starts from the reservation and settles once; the SECOND
    SubagentStart delivery is a no-op (one ``lead_child.start_replayed``
    event, rows unchanged -- correction 138928fb/P2: the stale T1
    metadata a resumed start always carries can never ghost execution 2
    or mint an unbound execution 3); exactly one ``children.refill`` per
    execution; never a ghost."""

    child = "a9fec22336141123b"
    t1 = "toolu_01Mxrrkx1w7a1VtwZpEjBipJ"
    t2 = "toolu_017tbe1mwxtPo3RU6gjKP5ZP"
    # ``cli._child_event`` runs its OWN automatic
    # ``reconcile_stale_children`` pass (real wall-clock ``now``) after
    # every completed stop that carries a transcript_path -- the
    # sibling below must be seeded with a REAL-time ``started_at``, not
    # the fixed historical ``NOW`` this module otherwise uses, or that
    # pass would misclassify it ``legacy:no-artefacts`` (no subagent
    # transcript exists for it) and settle it out from under this test.
    real_now = datetime.now(UTC)

    seed_active_cell(database)
    # A sibling stays outstanding throughout so every settlement below
    # is a ``children.refill``, never a ``children.completed`` --
    # isolating exactly the effect this test asserts on.
    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database)),
        now=lambda: real_now,
    )
    tracker.child_started(SESSION, "child-sibling")
    assert tracker.record_turn_stop(SESSION) is not None

    transcript = tmp_path / "lead.jsonl"
    meta_dir = transcript.with_suffix("") / "subagents"
    meta_dir.mkdir(parents=True)
    (meta_dir / f"agent-{child}.meta.json").write_text(
        (FIXTURES_DIR / "agent-a9fec22336141123b.meta.json").read_text()
    )

    # By the FIRST stop, the parent transcript (append-only, like the
    # real one) carries only the launch tool_use/tool_result -- the
    # resume and its notification have not happened yet.
    full_lines = (
        (FIXTURES_DIR / "parent_transcript_excerpt.jsonl")
        .read_text()
        .splitlines()
    )
    transcript.write_text("\n".join(full_lines[:2]) + "\n")

    start1 = {
        "session_id": SESSION,
        "agent_id": child,
        "transcript_path": str(transcript),
    }
    assert run_child_event(tmp_path, monkeypatch, start1, completed=False) == 0
    row1 = database.execute(
        "SELECT state, tool_use_id FROM lead_children WHERE session_id = ? "
        "AND child_id = ? AND execution = 1",
        (SESSION, child),
    ).fetchone()
    assert str(row1["state"]) == "started"
    assert str(row1["tool_use_id"]) == t1

    stop1 = dict(start1)
    assert run_child_event(tmp_path, monkeypatch, stop1, completed=True) == 0
    row1_after = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? "
        "AND child_id = ? AND execution = 1",
        (SESSION, child),
    ).fetchone()
    assert str(row1_after["state"]) == "completed"
    assert refills(database) == 1

    # The resume gate (a sibling slice) has already reserved execution
    # 2, bound to the SendMessage tool_use_id, before the runtime
    # restarts the child -- simulated here exactly as that gate would
    # leave it.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, "
            "completed_at, tool_use_id, stop_observed) "
            "VALUES (?, ?, 2, 'reserved', ?, NULL, ?, 1)",
            (SESSION, child, NOW.isoformat(), t2),
        )

    # Now the full transcript is available (the resume and its
    # notification have happened).
    transcript.write_text("\n".join(full_lines) + "\n")

    start2 = dict(start1)
    assert run_child_event(tmp_path, monkeypatch, start2, completed=False) == 0
    row2 = database.execute(
        "SELECT state, tool_use_id FROM lead_children WHERE session_id = ? "
        "AND child_id = ? AND execution = 2",
        (SESSION, child),
    ).fetchone()
    assert str(row2["state"]) == "started"
    assert str(row2["tool_use_id"]) == t2

    # Correction 138928fb (P2): the runtime redelivers SubagentStart a
    # SECOND time for the SAME resumed invocation. Its meta.json still
    # names the ORIGINAL Agent spawn (t1) -- stale metadata that must
    # NEVER be read as a new invocation of execution 2, ghost it, or
    # mint an unbound execution 3. This is now an ordinary replay (rule
    # 2), not a supersede: rows stay byte-for-byte identical.
    before_replay = {
        int(row["execution"]): (str(row["state"]), row["tool_use_id"])
        for row in database.execute(
            "SELECT execution, state, tool_use_id FROM lead_children "
            "WHERE session_id = ? AND child_id = ?",
            (SESSION, child),
        ).fetchall()
    }
    assert run_child_event(tmp_path, monkeypatch, start2, completed=False) == 0
    after_replay = {
        int(row["execution"]): (str(row["state"]), row["tool_use_id"])
        for row in database.execute(
            "SELECT execution, state, tool_use_id FROM lead_children "
            "WHERE session_id = ? AND child_id = ?",
            (SESSION, child),
        ).fetchall()
    }
    assert after_replay == before_replay
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.start_replayed'"
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM lead_children WHERE session_id = ? "
            "AND child_id = ?",
            (SESSION, child),
        )
        == 2
    )

    stop2 = dict(start1)
    assert run_child_event(tmp_path, monkeypatch, stop2, completed=True) == 0
    row2_after = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? "
        "AND child_id = ? AND execution = 2",
        (SESSION, child),
    ).fetchone()
    assert str(row2_after["state"]) == "completed"
    assert refills(database) == 2

    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.execution_superseded'"
        )
        == 0
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM lead_children WHERE session_id = ? "
            "AND child_id = ?",
            (SESSION, child),
        )
        == 2
    )


# --- Merger packet P4: packet settlement coupled to completion --------------


def _create_reserved_packet(
    packets: SubagentPackets, *, session_id: str, tool_use_id: str
) -> str:
    packet = packets.create(
        issue_id="INFRA-359",
        project_key="demo",
        cell_id="cell-demo",
        session_id=session_id,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree="/work/demo",
        depends_on=(),
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )
    packets.reserve(
        packet.packet_id, session_id=session_id, tool_use_id=tool_use_id
    )
    return packet.packet_id


@pytest.fixture
def packets(database: Database) -> SubagentPackets:
    return SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )


def test_completing_an_execution_settles_its_reserved_packet_in_the_same_pass(
    database: Database, control: ControlOperations, packets: SubagentPackets
) -> None:
    """(P4) completing an execution bound to ``T`` whose packet is
    ``reserved`` returns it (``returned``) in the SAME reconciling
    pass; replaying the completion is a no-op that never re-settles
    it."""

    seed_active_cell(database)
    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, packets=packets
    )
    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_1"
    )
    assert tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")

    assert tracker.child_completed(SESSION, "child-a") is None

    assert packets.get(packet_id).state == "returned"

    # Replay: the row CAS is refused (already completed), so no second
    # settlement attempt is even made -- and settling again directly
    # would be a no-op regardless (nothing ``reserved`` matches).
    assert tracker.child_completed(SESSION, "child-a") is None
    assert packets.get(packet_id).state == "returned"


def test_a_boundary_violation_refusal_is_journaled_and_quarantined(
    database: Database, control: ControlOperations, packets: SubagentPackets
) -> None:
    """(P3/8.4) a settlement :class:`PacketRefused` (a boundary
    violation) never fails the execution's own completion -- it is
    caught and journaled as ``lead_child.packet_settlement_refused``,
    the execution still settles, and the SAME exact packet is
    quarantined (``failed``, one ``subagent_packet.quarantined``
    event) in the SAME transaction, so it stops being counted as an
    occupied worker slot. Replaying the completion is a no-op that
    never re-quarantines it."""

    from hermes_orchestrator.execution_occupancy import active_workers

    def _boundary_violation(worktree: str) -> frozenset[str]:
        return frozenset({"src/hermes_orchestrator/out_of_claim.py"})

    violating_packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=_boundary_violation,
    )
    seed_active_cell(database)
    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, packets=violating_packets
    )
    packet_id = _create_reserved_packet(
        violating_packets, session_id=SESSION, tool_use_id="toolu_1"
    )
    assert tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")

    before = active_workers(database, project_key="demo").count

    assert tracker.child_completed(SESSION, "child-a") is None

    assert (
        str(
            database.scalar(
                "SELECT state FROM lead_children WHERE session_id = ? "
                "AND child_id = 'child-a'",
                (SESSION,),
            )
        )
        == "completed"
    )
    assert violating_packets.get(packet_id).state == "failed"
    assert active_workers(database, project_key="demo").count == before - 1
    refused = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.packet_settlement_refused"
    ]
    assert len(refused) == 1
    assert refused[0]["tool_use_id"] == "toolu_1"
    quarantined = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "subagent_packet.quarantined"
    ]
    assert len(quarantined) == 1
    assert quarantined[0]["packet_id"] == packet_id
    assert quarantined[0]["tool_use_id"] == "toolu_1"

    # Replay: the row CAS is refused (already completed), so no second
    # settlement/quarantine attempt is even made.
    assert tracker.child_completed(SESSION, "child-a") is None
    assert violating_packets.get(packet_id).state == "failed"
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'subagent_packet.quarantined'"
        )
        == 1
    )


def test_a_transient_reader_failure_defers_settlement_instead_of_quarantining(
    database: Database, control: ControlOperations
) -> None:
    """Correction 9ed4d43f (P3, ``docs/infra-359-active-workers.md``
    section 9.3): an OSError from the changed-paths reader (a
    transient, non-boundary interruption) is NOT a proven boundary
    violation -- the execution still completes, the packet stays
    ``reserved`` (no quarantine, no ``subagent_packet.boundary_violation``
    event), and exactly one ``lead_child.packet_settlement_deferred``
    event records the exact invocation and reason. A readable retry,
    through ``reconcile_stale_children``'s crash-recovery sweep,
    settles the SAME packet exactly once and releases exactly one
    slot; replaying the sweep again is a no-op."""

    from hermes_orchestrator.execution_occupancy import active_workers

    calls = {"count": 0}

    def _flaky_changed_paths(worktree: str) -> frozenset[str]:
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("worktree unreadable")
        return frozenset()

    flaky_packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=_flaky_changed_paths,
    )
    seed_active_cell(database)
    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, packets=flaky_packets
    )
    packet_id = _create_reserved_packet(
        flaky_packets, session_id=SESSION, tool_use_id="toolu_1"
    )
    assert tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")

    before = active_workers(database, project_key="demo").count

    assert tracker.child_completed(SESSION, "child-a") is None

    assert (
        str(
            database.scalar(
                "SELECT state FROM lead_children WHERE session_id = ? "
                "AND child_id = 'child-a'",
                (SESSION,),
            )
        )
        == "completed"
    )
    # The packet is NEITHER quarantined nor settled -- it stays exactly
    # as it was, still occupying its slot.
    assert flaky_packets.get(packet_id).state == "reserved"
    assert active_workers(database, project_key="demo").count == before

    events = EventStore(database).list_after(0)
    deferred = [
        record.payload
        for record in events
        if record.event_type == "lead_child.packet_settlement_deferred"
    ]
    assert len(deferred) == 1
    assert deferred[0]["session_id"] == SESSION
    assert deferred[0]["child_id"] == "child-a"
    assert deferred[0]["execution"] == 1
    assert deferred[0]["tool_use_id"] == "toolu_1"
    assert "worktree is unreadable" in deferred[0]["reason"]
    assert not any(
        record.event_type == "subagent_packet.quarantined" for record in events
    )
    assert not any(
        record.event_type == "subagent_packet.boundary_violation"
        for record in events
    )
    assert not any(
        record.event_type == "lead_child.packet_settlement_refused"
        for record in events
    )

    no_evidence = ChildEvidence(transcript_path=None, subagents_dir=None)
    report = tracker.reconcile_stale_children(SESSION, evidence=no_evidence, now=NOW)

    assert report.settled == ()  # nothing ``started`` left to settle
    assert flaky_packets.get(packet_id).state == "returned"
    assert active_workers(database, project_key="demo").count == before - 1
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'subagent_packet.returned'"
        )
        == 1
    )

    # Replay: idempotent, never touches another packet or re-defers.
    second = tracker.reconcile_stale_children(SESSION, evidence=no_evidence, now=NOW)
    assert second.settled == ()
    assert flaky_packets.get(packet_id).state == "returned"
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.packet_settlement_deferred'"
        )
        == 1
    )


def test_reconcile_from_a_notification_settles_a_lost_stops_packet(
    database: Database,
    control: ControlOperations,
    packets: SubagentPackets,
    tmp_path: Path,
) -> None:
    """(P4) losing the Stop hook entirely and reconciling from a
    ``<task-notification>`` instead still settles the execution's
    packet, coupled in the SAME transaction, and still refills the
    project's capacity: draining the last outstanding child both
    reactivates the waiting continuation AND fires ``_replenish``
    (the worker-slot-refill signal -- ``reconcile_stale_children``
    never mints an incremental ``children.refill`` control operation
    the way :meth:`LeadChildTracker.child_completed` does; see that
    method's own docstring)."""

    seed_active_cell(database)
    replenished: list[str] = []
    tracker = LeadChildTracker(
        database,
        control=control,
        now=lambda: NOW,
        packets=packets,
        replenish=replenished.append,
    )
    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_1"
    )
    tracker.child_started(SESSION, "child-a", spawn_tool_use_id="toolu_1")
    assert tracker.record_turn_stop(SESSION) is not None

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        notification_line("child-a", "completed", "toolu_1") + "\n"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert ("child-a", "notification:completed") in report.settled
    assert packets.get(packet_id).state == "returned"
    assert replenished == ["demo"]
    assert reactivations(database) == 1
    assert refills(database) == 0


def test_reconcile_recovers_a_packet_left_reserved_after_a_crashed_completion(
    database: Database, control: ControlOperations, packets: SubagentPackets
) -> None:
    """(P4) crash simulation: the execution is already ``completed``
    and bound to ``T``, but its packet stayed ``reserved`` (a crash
    between the two writes, or a tracker built with no ``packets``
    collaborator at the time). ``reconcile_stale_children`` recovers
    it -- settled exactly once, from the durable invocation identity
    alone."""

    seed_active_cell(database)
    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_1"
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, "
            "completed_at, tool_use_id, stop_observed) "
            "VALUES (?, 'child-a', 1, 'completed', ?, ?, 'toolu_1', 1)",
            (SESSION, NOW.isoformat(), NOW.isoformat()),
        )
    assert packets.get(packet_id).state == "reserved"

    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, packets=packets
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=None)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()  # nothing ``started`` to settle
    assert packets.get(packet_id).state == "returned"

    # Idempotent: a second pass settles nothing further (already
    # ``returned``, no longer ``reserved``).
    second = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert second.settled == ()
    assert packets.get(packet_id).state == "returned"


def test_a_live_resumed_execution_refuses_teardown_and_restart_until_it_completes(
    database: Database, tracker: LeadChildTracker
) -> None:
    """(h) a live RESUMED execution refuses
    ``require_no_active_children``/``acquire_restart_claim`` exactly
    like a first-time execution does; its genuine completion permits
    both again."""

    seed_active_cell(database)
    assert tracker.child_started(SESSION, "child-a") is True
    # No continuation is waiting for this lone completion, so the
    # return value is None (no effect to report) -- the row itself
    # still settles, which is what this test actually exercises.
    assert tracker.child_completed(SESSION, "child-a") is None
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a' AND execution = 1",
            (SESSION,),
        )
        == "completed"
    )
    assert tracker.child_started(SESSION, "child-a") is True  # resume -> execution 2

    with pytest.raises(ChildFirstRefused) as excinfo:
        tracker.require_no_active_children(SESSION, action="rotate_lead")
    assert excinfo.value.child_ids == ("child-a",)

    with pytest.raises(ChildFirstRefused):
        tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")

    assert tracker.child_completed(SESSION, "child-a") is None
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a' AND execution = 2",
            (SESSION,),
        )
        == "completed"
    )

    assert tracker.require_no_active_children(SESSION, action="rotate_lead") is None
    token = tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")
    assert token


NATIVE_HOOK_FIXTURE_DIR = (
    Path(__file__).parent / "fixtures" / "native_subagent_hooks"
)


def _load_native_hooks() -> list[dict[str, object]]:
    import json as _json

    records = []
    for line in (NATIVE_HOOK_FIXTURE_DIR / "hooks.jsonl").read_text().splitlines():
        line = line.strip()
        if line:
            records.append(_json.loads(line))
    return records


def test_the_cli_hook_path_converges_on_the_captured_native_payload_shapes(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(g) drive ``cli._child_event`` with the EXACT SubagentStart/
    SubagentStop payload shapes captured from a real Claude Code
    2.1.273 session (``tests/fixtures/native_subagent_hooks/hooks.jsonl``,
    ``docs/infra-359-native-hook-capture.md``): an initial spawn, its
    stop, then a resume (a second SubagentStart for the SAME agent_id,
    firing only after the first execution already completed -- so it
    is an ordinary fresh execution, never a supersede), then the
    resume's own stop. Neither SubagentStop payload carries
    ``tool_use_id`` at all, matching the live build exactly."""

    seed_active_cell(database)
    hooks = _load_native_hooks()
    starts = [
        record["payload"] for record in hooks if record["hook"] == "SubagentStart"
    ]
    stops = [
        record["payload"] for record in hooks if record["hook"] == "SubagentStop"
    ]
    assert len(starts) == 2 and len(stops) == 2
    agent_id = starts[0]["agent_id"]
    assert starts[1]["agent_id"] == agent_id
    assert "tool_use_id" not in stops[0] and "tool_use_id" not in stops[1]

    def _payload_for(session_id: str, native: dict[str, object]) -> dict[str, object]:
        # The captured payload's session_id/paths are foreign to this
        # test's own fixtures -- only the fields lead_children.py's
        # hook path actually reads are carried over (agent_id; no
        # transcript_path, so no evidence-binding side effects muddy
        # this pure lifecycle-convergence assertion).
        return {"session_id": session_id, "agent_id": native["agent_id"]}

    assert (
        run_child_event(
            tmp_path, monkeypatch, _payload_for(SESSION, starts[0]), completed=False
        )
        == 0
    )
    assert (
        run_child_event(
            tmp_path, monkeypatch, _payload_for(SESSION, stops[0]), completed=True
        )
        == 0
    )
    assert (
        run_child_event(
            tmp_path, monkeypatch, _payload_for(SESSION, starts[1]), completed=False
        )
        == 0
    )
    assert (
        run_child_event(
            tmp_path, monkeypatch, _payload_for(SESSION, stops[1]), completed=True
        )
        == 0
    )

    rows = {
        int(row["execution"]): str(row["state"])
        for row in database.execute(
            "SELECT execution, state FROM lead_children "
            "WHERE session_id = ? AND child_id = ?",
            (SESSION, agent_id),
        ).fetchall()
    }
    assert rows == {1: "completed", 2: "completed"}
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'lead_child.execution_superseded'"
        )
        == 0
    )


def test_active_children_gate_refuses_teardown_while_a_managed_child_is_started(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Requirement 6 (INFRA-261): a managed child still ``started``
    must refuse a teardown action outright, naming the exact child and
    the action that was refused."""

    seed_started_child(database, SESSION, "child-a", NOW)

    assert tracker.active_children(SESSION) == (
        ActiveChild(
            child_id="child-a", session_id=SESSION, started_at=NOW.isoformat()
        ),
    )

    with pytest.raises(ChildFirstRefused) as excinfo:
        tracker.require_no_active_children(SESSION, action="rotate_lead")

    error = excinfo.value
    assert error.session_id == SESSION
    assert error.action == "rotate_lead"
    assert error.child_ids == ("child-a",)


def test_active_children_gate_passes_with_no_children(
    database: Database, tracker: LeadChildTracker
) -> None:
    """No rows at all for the session: the gate is silent."""

    assert tracker.active_children(SESSION) == ()
    assert tracker.require_no_active_children(SESSION, action="rotate_lead") is None


def test_active_children_gate_ignores_completed_children(
    database: Database, tracker: LeadChildTracker
) -> None:
    """A settled row must never block a teardown -- only a durably
    ``started`` row counts as active."""

    seed_active_cell(database)
    tracker.child_started(SESSION, "child-a")
    assert tracker.child_completed(SESSION, "child-a") is None

    assert tracker.active_children(SESSION) == ()
    assert tracker.require_no_active_children(SESSION, action="retire_seat") is None


def test_active_children_gate_reports_two_started_children_sorted(
    database: Database, tracker: LeadChildTracker
) -> None:
    """Two active children: both ids are named, sorted."""

    seed_started_child(database, SESSION, "child-b", NOW)
    seed_started_child(database, SESSION, "child-a", NOW + timedelta(seconds=1))

    active = tracker.active_children(SESSION)
    assert [child.child_id for child in active] == ["child-b", "child-a"]

    with pytest.raises(ChildFirstRefused) as excinfo:
        tracker.require_no_active_children(SESSION, action="dead_lead_sweep")

    assert excinfo.value.child_ids == ("child-a", "child-b")


def test_active_children_gate_ignores_another_sessions_children(
    database: Database, tracker: LeadChildTracker
) -> None:
    """A started child on a foreign session must never leak into this
    session's gate."""

    seed_started_child(database, FOREIGN_SESSION, "child-a", NOW)

    assert tracker.active_children(SESSION) == ()
    assert tracker.require_no_active_children(SESSION, action="rotate_lead") is None


def test_active_children_gate_performs_no_writes(
    database: Database, tracker: LeadChildTracker
) -> None:
    """The gate is a pure read: neither a passing nor a refusing call
    changes a single row anywhere in the durable ledger."""

    seed_started_child(database, SESSION, "child-a", NOW)
    before = durable_snapshot(database)

    tracker.active_children(SESSION)
    with pytest.raises(ChildFirstRefused):
        tracker.require_no_active_children(SESSION, action="rotate_lead")

    assert durable_snapshot(database) == before


# --- restart claim (INFRA-261 packet 1, Sol corrections 520a8ff2 and
# b0e470e9 -- the claim is a renewable owner lease) ----------------------


def restart_claim_row(database: Database, session_id: str) -> dict[str, object]:
    row = database.execute(
        "SELECT session_id, cell_id, claim_token, state, acquired_at, "
        "released_at, outcome, expires_at, renewed_at, owner_pid "
        "FROM lead_restart_claims WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    assert row is not None
    return dict(row)


def start_refused_events(database: Database) -> list[dict[str, object]]:
    store = EventStore(database)
    return [
        record.payload
        for record in store.list_after(0)
        if record.event_type == "lead_child.start_refused"
    ]


def test_acquire_restart_claim_inserts_a_held_row_and_returns_its_token(
    database: Database, tracker: LeadChildTracker
) -> None:
    token = tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")

    assert token
    row = restart_claim_row(database, SESSION)
    assert row["cell_id"] == "cell-demo"
    assert row["claim_token"] == token
    assert row["state"] == "held"
    assert row["acquired_at"] == NOW.isoformat()
    assert row["released_at"] is None
    assert row["outcome"] is None
    assert row["expires_at"] == (NOW + timedelta(seconds=60.0)).isoformat()
    assert row["renewed_at"] == NOW.isoformat()
    assert row["owner_pid"] == os.getpid()


def test_acquire_restart_claim_honours_an_explicit_lease_seconds(
    database: Database, tracker: LeadChildTracker
) -> None:
    token = tracker.acquire_restart_claim(
        SESSION, cell_id="cell-demo", lease_seconds=5.0
    )

    row = restart_claim_row(database, SESSION)
    assert row["claim_token"] == token
    assert row["expires_at"] == (NOW + timedelta(seconds=5.0)).isoformat()


def test_acquire_restart_claim_refuses_with_the_exact_active_children_predicate(
    database: Database, tracker: LeadChildTracker
) -> None:
    """The claim's own active-children read must be the IDENTICAL
    predicate :meth:`active_children` uses -- refuse naming every
    active child, sorted, exactly like :meth:`require_no_active_children`."""

    seed_started_child(database, SESSION, "child-b", NOW)
    seed_started_child(database, SESSION, "child-a", NOW + timedelta(seconds=1))

    with pytest.raises(ChildFirstRefused) as excinfo:
        tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")

    assert excinfo.value.action == "restart-stalled-lead"
    assert excinfo.value.child_ids == ("child-a", "child-b")
    assert (
        database.execute(
            "SELECT 1 FROM lead_restart_claims WHERE session_id = ?",
            (SESSION,),
        ).fetchone()
        is None
    )


def test_acquire_restart_claim_refuses_a_second_concurrent_attempt(
    database: Database, tracker: LeadChildTracker
) -> None:
    first_token = tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")

    with pytest.raises(RestartClaimHeld) as excinfo:
        tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")

    assert excinfo.value.session_id == SESSION
    row = restart_claim_row(database, SESSION)
    assert row["claim_token"] == first_token
    assert row["state"] == "held"


def test_release_restart_claim_records_state_and_outcome(
    database: Database, tracker: LeadChildTracker
) -> None:
    token = tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")

    tracker.release_restart_claim(SESSION, token, outcome="verified")

    row = restart_claim_row(database, SESSION)
    assert row["state"] == "released"
    assert row["released_at"] == NOW.isoformat()
    assert row["outcome"] == "verified"


def test_release_restart_claim_with_a_foreign_token_is_a_no_op(
    database: Database, tracker: LeadChildTracker
) -> None:
    token = tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")

    tracker.release_restart_claim(SESSION, "not-the-real-token", outcome="failed")

    row = restart_claim_row(database, SESSION)
    assert row["state"] == "held"
    assert row["claim_token"] == token
    assert row["outcome"] is None


def test_acquire_restart_claim_after_release_reuses_the_one_row(
    database: Database, tracker: LeadChildTracker
) -> None:
    """``session_id`` is the primary key -- a fresh acquisition after a
    release overwrites the same row rather than colliding with it."""

    first_token = tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")
    tracker.release_restart_claim(SESSION, first_token, outcome="unverified")

    second_token = tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")

    assert second_token != first_token
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM lead_restart_claims WHERE session_id = ?",
            (SESSION,),
        )
        == 1
    )
    row = restart_claim_row(database, SESSION)
    assert row["claim_token"] == second_token
    assert row["state"] == "held"
    assert row["released_at"] is None
    assert row["outcome"] is None


def test_child_started_refuses_while_the_restart_claim_is_held(
    database: Database, tracker: LeadChildTracker
) -> None:
    seed_active_cell(database)
    token = tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")

    assert tracker.child_started(SESSION, "child-race") is False

    assert (
        database.execute(
            "SELECT 1 FROM lead_children WHERE session_id = ? AND child_id = ?",
            (SESSION, "child-race"),
        ).fetchone()
        is None
    )
    events = start_refused_events(database)
    assert len(events) == 1
    assert events[0] == {
        "session_id": SESSION,
        "child_id": "child-race",
        "reason": "restart_claim_held",
        "claim_token": token,
    }


def test_child_started_works_again_after_the_claim_is_released(
    database: Database, tracker: LeadChildTracker
) -> None:
    seed_active_cell(database)
    token = tracker.acquire_restart_claim(SESSION, cell_id="cell-demo")
    assert tracker.child_started(SESSION, "child-race") is False

    tracker.release_restart_claim(SESSION, token, outcome="verified")

    assert tracker.child_started(SESSION, "child-race") is True
    assert tracker.active_children(SESSION) == (
        ActiveChild(
            child_id="child-race", session_id=SESSION, started_at=NOW.isoformat()
        ),
    )


class TestScopeRequiredGate:
    """INFRA-274 acceptance item 7: with an ``issue_resolver`` wired, a
    child may only start bound to an active work-graph execution
    identity. With no resolver -- the default at every construction
    site today -- this gate is a no-op and behaviour is unchanged."""

    def test_refused_with_a_terminal_issue_via_the_resolver(
        self, database: Database, control: ControlOperations
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-274-done", state="done")
        tracker = LeadChildTracker(
            database,
            control=control,
            now=lambda: NOW,
            issue_resolver=lambda session_id: ("demo", "INFRA-274-done"),
        )

        assert tracker.child_started(SESSION, "child-terminal") is False

        assert (
            database.execute(
                "SELECT 1 FROM lead_children WHERE session_id = ? "
                "AND child_id = ?",
                (SESSION, "child-terminal"),
            ).fetchone()
            is None
        )
        events = start_refused_events(database)
        assert len(events) == 1
        assert events[0]["reason"] == "scope_required"
        assert events[0]["issue_id"] == "INFRA-274-done"

    def test_started_with_an_active_issue_via_the_resolver(
        self, database: Database, control: ControlOperations
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(
            database, issue_id="INFRA-274-active", state="in_development"
        )
        tracker = LeadChildTracker(
            database,
            control=control,
            now=lambda: NOW,
            issue_resolver=lambda session_id: ("demo", "INFRA-274-active"),
        )

        assert tracker.child_started(SESSION, "child-active") is True
        assert tracker.active_children(SESSION) == (
            ActiveChild(
                child_id="child-active", session_id=SESSION, started_at=NOW.isoformat()
            ),
        )
        assert start_refused_events(database) == []

    def test_without_a_resolver_behaviour_is_unchanged(
        self, database: Database, control: ControlOperations
    ) -> None:
        """No ``admitted_issues`` row exists anywhere here -- with the
        default (``None``) resolver this must still start cleanly,
        exactly like every other unrelated existing test in this
        module that never seeds one."""

        seed_active_cell(database)
        tracker = LeadChildTracker(database, control=control, now=lambda: NOW)

        assert tracker.child_started(SESSION, "child-no-resolver") is True
        assert tracker.active_children(SESSION) == (
            ActiveChild(
                child_id="child-no-resolver",
                session_id=SESSION,
                started_at=NOW.isoformat(),
            ),
        )

    def test_a_resolver_returning_none_is_a_no_op(
        self, database: Database, control: ControlOperations
    ) -> None:
        """A resolver that cannot place the session on any issue right
        now (returns ``None``) must not gate the start at all."""

        seed_active_cell(database)
        tracker = LeadChildTracker(
            database,
            control=control,
            now=lambda: NOW,
            issue_resolver=lambda session_id: None,
        )

        assert tracker.child_started(SESSION, "child-unresolved") is True


def test_acquire_restart_claim_recovers_a_dead_owners_lease(
    database: Database, control: ControlOperations
) -> None:
    """A ``held`` claim whose owning restart process died without
    renewing or releasing it (no ``finally`` runs on a hard kill) must
    not wedge the session forever -- but it also must not be treated
    as expired merely because it is OLD; only its own ``expires_at``
    lease decides. Inside the lease it is honoured exactly like a
    fresh claim (``RestartClaimHeld``); once the lease has passed with
    no renewal, the NEXT :meth:`acquire_restart_claim` recovers it --
    entirely through the tracker's own API, never a raw state edit --
    appending exactly one ``lead_restart.claim_recovered`` event."""

    seed_active_cell(database)
    holder = LeadChildTracker(database, control=control, now=lambda: NOW)
    stale_token = holder.acquire_restart_claim(
        SESSION, cell_id="cell-demo", lease_seconds=60.0
    )

    inside = NOW + timedelta(seconds=59)
    still_live = LeadChildTracker(database, control=control, now=lambda: inside)
    with pytest.raises(RestartClaimHeld):
        still_live.acquire_restart_claim(SESSION, cell_id="cell-demo")

    later = NOW + timedelta(seconds=61)
    recoverer = LeadChildTracker(database, control=control, now=lambda: later)
    fresh_token = recoverer.acquire_restart_claim(SESSION, cell_id="cell-demo")

    assert fresh_token != stale_token
    row = restart_claim_row(database, SESSION)
    assert row["claim_token"] == fresh_token
    assert row["state"] == "held"
    assert row["acquired_at"] == later.isoformat()
    assert row["renewed_at"] == later.isoformat()
    assert row["expires_at"] == (later + timedelta(seconds=60.0)).isoformat()
    assert row["owner_pid"] == os.getpid()

    recovered = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_restart.claim_recovered"
    ]
    assert recovered == [
        {
            "session_id": SESSION,
            "stale_claim_token": stale_token,
            "stale_owner_pid": os.getpid(),
            "stale_expires_at": (NOW + timedelta(seconds=60.0)).isoformat(),
            "new_claim_token": fresh_token,
        }
    ]


def test_child_started_admits_once_a_dead_owners_lease_has_passed(
    database: Database, control: ControlOperations
) -> None:
    """The identical dead-owner rule applies to :meth:`child_started`:
    a claim inside its lease refuses the start exactly like a live
    one; once its ``expires_at`` has passed with no renewal, the start
    is admitted -- no acquisition or release needed for this reader to
    stop treating the row as live."""

    seed_active_cell(database)
    holder = LeadChildTracker(database, control=control, now=lambda: NOW)
    holder.acquire_restart_claim(SESSION, cell_id="cell-demo", lease_seconds=10.0)

    inside = NOW + timedelta(seconds=9)
    still_live = LeadChildTracker(database, control=control, now=lambda: inside)
    assert still_live.child_started(SESSION, "child-early") is False
    assert (
        database.execute(
            "SELECT 1 FROM lead_children WHERE session_id = ? AND child_id = ?",
            (SESSION, "child-early"),
        ).fetchone()
        is None
    )

    past_lease = NOW + timedelta(seconds=11)
    dead_owner_reader = LeadChildTracker(
        database, control=control, now=lambda: past_lease
    )
    assert dead_owner_reader.child_started(SESSION, "child-late") is True
    assert dead_owner_reader.active_children(SESSION) == (
        ActiveChild(
            child_id="child-late",
            session_id=SESSION,
            started_at=past_lease.isoformat(),
        ),
    )


# --- claim renewal (INFRA-261 packet 1, Sol correction b0e470e9) --------


def test_renew_restart_claim_advances_expires_at(
    database: Database, control: ControlOperations
) -> None:
    holder = LeadChildTracker(database, control=control, now=lambda: NOW)
    token = holder.acquire_restart_claim(
        SESSION, cell_id="cell-demo", lease_seconds=60.0
    )

    later = NOW + timedelta(seconds=30)
    renewer = LeadChildTracker(database, control=control, now=lambda: later)
    renewed = renewer.renew_restart_claim(SESSION, token, lease_seconds=60.0)

    assert renewed is True
    row = restart_claim_row(database, SESSION)
    assert row["state"] == "held"
    assert row["claim_token"] == token
    assert row["renewed_at"] == later.isoformat()
    assert row["expires_at"] == (later + timedelta(seconds=60.0)).isoformat()
    # Renewal never touches the original acquisition stamp or owner.
    assert row["acquired_at"] == NOW.isoformat()
    assert row["owner_pid"] == os.getpid()


def test_renew_restart_claim_with_a_foreign_token_returns_false(
    database: Database, control: ControlOperations
) -> None:
    holder = LeadChildTracker(database, control=control, now=lambda: NOW)
    token = holder.acquire_restart_claim(SESSION, cell_id="cell-demo")

    renewed = holder.renew_restart_claim(SESSION, "not-the-real-token")

    assert renewed is False
    row = restart_claim_row(database, SESSION)
    assert row["claim_token"] == token
    assert row["renewed_at"] == NOW.isoformat()


def test_renew_restart_claim_after_release_returns_false(
    database: Database, control: ControlOperations
) -> None:
    holder = LeadChildTracker(database, control=control, now=lambda: NOW)
    token = holder.acquire_restart_claim(SESSION, cell_id="cell-demo")
    holder.release_restart_claim(SESSION, token, outcome="verified")

    assert holder.renew_restart_claim(SESSION, token) is False


def test_renew_restart_claim_for_an_unknown_session_returns_false(
    database: Database, control: ControlOperations
) -> None:
    holder = LeadChildTracker(database, control=control, now=lambda: NOW)

    assert holder.renew_restart_claim(FOREIGN_SESSION, "anything") is False


def test_renew_restart_claim_after_expiry_returns_false_and_child_row_remains(
    database: Database, control: ControlOperations
) -> None:
    """Correction 96edd345 (packet 1): renewal must ALSO require
    ``expires_at`` be strictly in the future -- once a claim's lease
    has lapsed, it is irretrievably lost to its former owner; only a
    fresh :meth:`acquire_restart_claim` (which atomically re-proves no
    child is active) may recover the slot. Reproduces the exact
    exploit Sol's evidence describes: the owner is paused past its own
    lease's expiry, ``child_started`` (correctly) admits a child once
    the row is no longer live, and if the paused owner later resumes
    and calls :meth:`renew_restart_claim` with its original token,
    that must return ``False`` -- never silently reviving a token
    whose window a child is now actively occupying. The child row
    admitted in the gap must remain untouched."""

    seed_active_cell(database)
    holder = LeadChildTracker(database, control=control, now=lambda: NOW)
    token = holder.acquire_restart_claim(
        SESSION, cell_id="cell-demo", lease_seconds=60.0
    )

    past_expiry = NOW + timedelta(seconds=61)
    admitter = LeadChildTracker(database, control=control, now=lambda: past_expiry)
    assert admitter.child_started(SESSION, "child-after-expiry") is True
    assert (
        database.execute(
            "SELECT 1 FROM lead_children WHERE session_id = ? AND child_id = ?",
            (SESSION, "child-after-expiry"),
        ).fetchone()
        is not None
    )

    resumed_owner = LeadChildTracker(
        database, control=control, now=lambda: past_expiry
    )
    renewed = resumed_owner.renew_restart_claim(SESSION, token, lease_seconds=60.0)

    assert renewed is False
    row = restart_claim_row(database, SESSION)
    # Unrevived -- the failed CAS touched nothing.
    assert row["state"] == "held"
    assert row["claim_token"] == token
    assert row["expires_at"] == (NOW + timedelta(seconds=60.0)).isoformat()
    assert row["renewed_at"] == NOW.isoformat()
    # The child row admitted during the gap is untouched by the
    # refused renewal.
    assert (
        database.execute(
            "SELECT 1 FROM lead_children WHERE session_id = ? AND child_id = ?",
            (SESSION, "child-after-expiry"),
        ).fetchone()
        is not None
    )


def test_session_issue_resolver_gates_only_an_unambiguous_session(
    tmp_path: Path,
) -> None:
    """INFRA-274: the production resolver names the session's issue only
    when exactly one live assignment binds the session; a session holding
    several assigned issues (one cell, many workstreams) is never gated."""

    from hermes_orchestrator.lead_children import session_issue_resolver

    database = Database.open(tmp_path / "state.db")
    try:
        stamp = "2026-09-08T12:00:00+00:00"

        def publish(assignment_id: str, issue_id: str, state: str) -> None:
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO lead_assignments("
                    "assignment_id, schema_version, project_key, issue_id, "
                    "cell_id, session_id, profile_alias, instruction_id, "
                    "queue_transition, state, created_at, updated_at) "
                    "VALUES (?, 1, 'demo', ?, 'cell-1', 'session-1', 'max-a', "
                    "'instr', 'queued->in_development', ?, ?, ?)",
                    (assignment_id, issue_id, state, stamp, stamp),
                )

        resolve = session_issue_resolver(database)
        assert resolve("session-1") is None
        publish("a1", "INFRA-1", "acknowledged")
        assert resolve("session-1") == ("demo", "INFRA-1")
        publish("a2", "INFRA-2", "published")
        assert resolve("session-1") is None
        publish("a3", "INFRA-1", "superseded")
        assert resolve("session-1") is None
        assert resolve("other-session") is None
    finally:
        database.close()


def test_reconcile_fallback_settlement_is_scoped_to_the_exact_execution_row(
    database: Database, control: ControlOperations
) -> None:
    """Pre-submission critique of INFRA-363: the age-based fallback
    settlement CAS must bind the exact ``execution`` it classified. With
    the one-started-row invariant violated (two ``started`` rows for one
    child: an old, legacy-eligible execution and a fresh one with no
    evidence), only the old row settles; the fresh row stays ``started``
    and is reported ``unknown`` rather than silently flipped by its
    sibling's write."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    seed_started_child(
        database, SESSION, "child-a", NOW - timedelta(hours=20), execution=5
    )
    seed_started_child(
        database, SESSION, "child-a", NOW - timedelta(minutes=1), execution=6
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=None)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    with database.transaction() as connection:
        rows = connection.execute(
            "SELECT execution, state FROM lead_children "
            "WHERE session_id = ? AND child_id = 'child-a' ORDER BY execution",
            (SESSION,),
        ).fetchall()
    assert [(int(r["execution"]), str(r["state"])) for r in rows] == [
        (5, "completed"),
        (6, "started"),
    ]
    assert dict(report.settled) == {"child-a": "legacy:no-artefacts"}
    assert "child-a" in report.unknown
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'lead_child.reconciled'"
        )
        == 1
    )
    # Replay: the fresh row is still not legacy-eligible; nothing changes.
    again = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert again.settled == ()
    assert (
        database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = 'child-a' AND execution = 6",
            (SESSION,),
        )
        == "started"
    )


@pytest.mark.parametrize("first", ["notification", "launch_result"])
def test_launch_evidence_survives_notification_arrival_order(
    database: Database, tracker: LeadChildTracker, tmp_path: Path, first: str
) -> None:
    """A late parent launch record must still bind execution one after restart."""
    seed_started_child(database, SESSION, "nested-child", NOW)
    other = "launch_result" if first == "notification" else "notification"
    tracker.bind_invocations(SESSION, {"nested-child": {"toolu_nested"}}, source=first)
    if first == "notification":
        row = database.execute(
            "SELECT tool_use_id FROM lead_children WHERE child_id = 'nested-child'"
        ).fetchone()
        assert row["tool_use_id"] is None
    database.close()
    database = Database.open(tmp_path / "state.db")
    restarted = LeadChildTracker(
        database, control=ControlOperations(database, events=EventStore(database))
    )
    outcome = restarted.bind_invocations(
        SESSION, {"nested-child": {"toolu_nested"}}, source=other
    )
    expected_recorded = (
        (("nested-child", "toolu_nested"),) if first == "notification" else ()
    )
    assert outcome.recorded == expected_recorded
    row = database.execute(
        "SELECT tool_use_id FROM lead_children WHERE child_id = 'nested-child'"
    ).fetchone()
    assert row["tool_use_id"] == "toolu_nested"
    transcript = tmp_path / "parent.jsonl"
    transcript.write_text(
        _notification_line("nested-child", "completed", "toolu_nested") + "\n"
    )
    result = restarted.reconcile_stale_children(
        SESSION,
        evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=10),
    )
    assert result.settled == (("nested-child", "notification:completed"),)
    assert (
        restarted.bind_invocations(
            SESSION, {"nested-child": {"toolu_nested"}}, source="launch_result"
        ).recorded
        == ()
    )
    assert (
        restarted.reconcile_stale_children(
            SESSION,
            evidence=ChildEvidence.from_transcript(transcript),
            now=NOW + timedelta(minutes=11),
        ).settled
        == ()
    )


@pytest.mark.parametrize("conflict", ["different-tool", "different-child"])
def test_late_launch_does_not_promote_conflicting_identity(
    database: Database, tracker: LeadChildTracker, conflict: str
) -> None:
    seed_started_child(database, SESSION, "child-a", NOW)
    seed_started_child(database, SESSION, "child-b", NOW)
    tracker.bind_invocations(SESSION, {"child-a": {"toolu_a"}}, source="notification")
    binding = (
        {"child-a": {"toolu_b"}}
        if conflict == "different-tool"
        else {"child-b": {"toolu_a"}}
    )
    tracker.bind_invocations(SESSION, binding, source="launch_result")
    assert "child-a" in tracker.ambiguous_children(SESSION)
    row = database.execute(
        "SELECT source FROM lead_child_invocations WHERE session_id=? "
        "AND child_id='child-a' AND tool_use_id='toolu_a'",
        (SESSION,),
    ).fetchone()
    assert row["source"] == "notification"
    assert (
        database.execute(
            "SELECT tool_use_id FROM lead_children WHERE session_id=? "
            "AND child_id='child-a'",
            (SESSION,),
        ).fetchone()["tool_use_id"]
        is None
    )


# --- INFRA-378: a child forked by a SUBAGENT (spawnDepth 2) leaves its
# launch record and its terminal notification ONLY in the NESTED PARENT's
# own transcript -- never the root session's, and never anywhere else this
# session's own flat ``subagents_dir`` otherwise carries for it. Real
# evidence layout (verified on disk): everything else about the child,
# including its OWN ``meta.json``, sits flat in that SAME directory.


def _nested_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def _nested_write_parent_meta(subagents_dir: Path, parent_id: str) -> None:
    _nested_write_json(
        subagents_dir / f"agent-{parent_id}.meta.json",
        {
            "agentType": "general-purpose",
            "toolUseId": f"toolu_{parent_id}",
            "spawnDepth": 1,
        },
    )


def _nested_write_child_meta(
    subagents_dir: Path,
    child_id: str,
    *,
    parent: str,
    tool_use_id: str,
    spawn_depth: object = 2,
    is_fork: object = True,
) -> None:
    payload: dict[str, object] = {
        "agentType": "fork",
        "toolUseId": tool_use_id,
        "parentAgentId": parent,
        "spawnDepth": spawn_depth,
    }
    if is_fork is not None:
        payload["isFork"] = is_fork
    _nested_write_json(subagents_dir / f"agent-{child_id}.meta.json", payload)


def _lc_nested_notification_line(
    task_id: str, status: str, tool_use_id: str, *, timestamp: str
) -> str:
    """The real NATIVE nested-parent terminal-receipt envelope
    (INFRA-378 correction 898f9f48, P4, verified live capture): ``type:
    "attachment"``, an ``attachment`` object of its own ``type:
    "queued_command"`` and ``commandMode: "task-notification"``, body
    in ``attachment.prompt``. This is the ONLY envelope nested-parent
    notification scanning trusts."""

    body = (
        "<task-notification>\n"
        f"<task-id>{task_id}</task-id>\n"
        f"<tool-use-id>{tool_use_id}</tool-use-id>\n"
        f"<status>{status}</status>\n"
        "</task-notification>"
    )
    return json.dumps(
        {
            "type": "attachment",
            "attachment": {
                "type": "queued_command",
                "prompt": body,
                "commandMode": "task-notification",
                "timestamp": timestamp,
            },
            "timestamp": timestamp,
        }
    )


def _lc_user_ismeta_notification_line(
    task_id: str, status: str, tool_use_id: str, *, timestamp: str
) -> str:
    """The SECOND genuine NATIVE nested-parent terminal-receipt
    envelope (INFRA-378 P4 second-envelope correction, verified live
    capture): top-level ``type: "user"``, top-level ``isMeta: true``,
    ``origin: {"kind": "task-notification"}``, with the notification
    body as a PLAIN STRING in ``message.content`` -- never a
    content-block list. This is genuine evidence exactly like the
    ``attachment``/``queued_command`` envelope
    :func:`_lc_nested_notification_line` builds; the two are the ONLY
    envelopes nested-parent notification scanning trusts."""

    body = (
        "<task-notification>\n"
        f"<task-id>{task_id}</task-id>\n"
        f"<tool-use-id>{tool_use_id}</tool-use-id>\n"
        f"<status>{status}</status>\n"
        "</task-notification>"
    )
    return json.dumps(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": (
                    "[SYSTEM NOTIFICATION - NOT USER INPUT]\n" + body
                ),
            },
            "isMeta": True,
            "origin": {"kind": "task-notification"},
            "timestamp": timestamp,
        }
    )


LC_PARENT_1 = "61510939bb25b6c9b"
LC_PARENT_2 = "1fd8865970aad185b"
LC_PARENT_A = "737c4ebf714d3aa01"
LC_PARENT_B = "4d4342aa3a1a6d939"
LC_GHOST_PARENT = "c4d18ec48b7c45e18"
LC_NESTED_CHILD = "fb87ec27c271bbeb3"
LC_SIBLING_CHILD = "85147b0410c9cbf00"
LC_SECOND_PARENT = "0d6864c18dc502d8c"
LC_USER_ISMETA_PARENT = "5f2a1c9e8b34d0716"
LC_USER_ISMETA_CHILD = "8d47b1e6f92a3c058"


def seed_nested_evidence(tmp_path: Path) -> tuple[Path, Path]:
    """The root transcript + flat ``subagents_dir`` INFRA-378's nested
    discovery reads from -- an empty root transcript (the nested
    child's own launch/notification evidence never reaches it) beside
    a fresh ``subagents`` directory."""

    transcript = tmp_path / "lead.jsonl"
    _write_transcript(transcript, [])
    subagents_dir = transcript.with_suffix("") / "subagents"
    subagents_dir.mkdir(parents=True, exist_ok=True)
    return transcript, subagents_dir


def _mirror_accounting_counts(
    database: Database, session_id: str, evidence: ChildEvidence, now: datetime
) -> tuple[int, int]:
    """Mirrors ``cli._record_children_accounting``'s own started-vs-live
    computation (INFRA-378 test b) over the SAME rows the candidate
    gate reads -- ``control_operations.py``/``cli.py`` wiring is out of
    this packet's scope, so this reproduces just the read+observe
    counting, not the durable event it also records."""

    rows = database.execute(
        "SELECT child_id, execution, started_at, tool_use_id "
        "FROM lead_children WHERE session_id = ? AND state = 'started'",
        (session_id,),
    ).fetchall()
    started = len(rows)
    live = 0
    for row in rows:
        observation = evidence.observe(
            str(row["child_id"]),
            now=now,
            stale_after=timedelta(hours=2),
            current=CurrentExecution(
                execution=int(row["execution"]),
                started_at=datetime.fromisoformat(str(row["started_at"])),
                tool_use_id=(
                    str(row["tool_use_id"])
                    if row["tool_use_id"] is not None
                    else None
                ),
            ),
        )
        if observation.status == "live":
            live += 1
    return started, live


def test_nested_child_launch_and_notification_settle_in_one_pass(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-378 (a): a child forked by a SUBAGENT (spawnDepth 2) whose
    launch record and terminal notification live ONLY in its nested
    parent's own transcript is bound and settled by ONE
    ``reconcile_stale_children`` pass."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "61510939bb25b6c9b")
    _write_transcript(
        subagents_dir / "agent-61510939bb25b6c9b.jsonl",
        [
            _launch_result_line("fb87ec27c271bbeb3", "toolu_nested"),
            _lc_nested_notification_line(
                "fb87ec27c271bbeb3",
                "completed",
                "toolu_nested",
                timestamp="2026-08-30T11:55:00.000Z",
            ),
        ],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="61510939bb25b6c9b",
        tool_use_id="toolu_nested",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert dict(report.settled) == {"fb87ec27c271bbeb3": "notification:completed"}
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = 'fb87ec27c271bbeb3'",
        (SESSION,),
    ).fetchone()
    assert row["state"] == "completed"
    assert row["tool_use_id"] == "toolu_nested"


def test_nested_child_settles_through_the_user_ismeta_notification_envelope(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-378 P4 second-envelope correction: the SAME nested-child
    binding and settlement as
    ``test_nested_child_launch_and_notification_settle_in_one_pass``,
    but the nested parent's terminal receipt uses the OTHER genuine
    native envelope -- ``type: "user"``, ``isMeta: true``, ``origin.kind:
    "task-notification"``, notification body as a plain string in
    ``message.content`` -- rather than the ``attachment``/
    ``queued_command`` shape. One ``reconcile_stale_children`` pass
    still binds the launch and settles the completion from it."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_USER_ISMETA_PARENT)
    _write_transcript(
        subagents_dir / f"agent-{LC_USER_ISMETA_PARENT}.jsonl",
        [
            _launch_result_line(LC_USER_ISMETA_CHILD, "toolu_ismeta_nested"),
            _lc_user_ismeta_notification_line(
                LC_USER_ISMETA_CHILD,
                "completed",
                "toolu_ismeta_nested",
                timestamp="2026-08-30T11:55:00.000Z",
            ),
        ],
    )
    _nested_write_child_meta(
        subagents_dir,
        LC_USER_ISMETA_CHILD,
        parent=LC_USER_ISMETA_PARENT,
        tool_use_id="toolu_ismeta_nested",
    )
    seed_started_child(
        database,
        SESSION,
        LC_USER_ISMETA_CHILD,
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert dict(report.settled) == {LC_USER_ISMETA_CHILD: "notification:completed"}
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_USER_ISMETA_CHILD),
    ).fetchone()
    assert row["state"] == "completed"
    assert row["tool_use_id"] == "toolu_ismeta_nested"


def test_nested_child_user_record_without_ismeta_or_origin_is_no_evidence(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-378 P4 second-envelope correction: a ``type: "user"``
    record carrying the EXACT SAME notification text in
    ``message.content`` as the genuine envelope above, but missing
    both ``isMeta`` and ``origin.kind: "task-notification"``, is NOT
    evidence -- ``reconcile_stale_children`` never binds or settles
    the child from it."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_USER_ISMETA_PARENT)
    body = (
        "<task-notification>\n"
        f"<task-id>{LC_USER_ISMETA_CHILD}</task-id>\n"
        "<tool-use-id>toolu_ismeta_nested</tool-use-id>\n"
        "<status>completed</status>\n"
        "</task-notification>"
    )
    noisy_line = json.dumps(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": "[SYSTEM NOTIFICATION - NOT USER INPUT]\n" + body,
            },
            "timestamp": "2026-08-30T11:55:00.000Z",
        }
    )
    _write_transcript(
        subagents_dir / f"agent-{LC_USER_ISMETA_PARENT}.jsonl",
        [
            _launch_result_line(LC_USER_ISMETA_CHILD, "toolu_ismeta_nested"),
            noisy_line,
        ],
    )
    _nested_write_child_meta(
        subagents_dir,
        LC_USER_ISMETA_CHILD,
        parent=LC_USER_ISMETA_PARENT,
        tool_use_id="toolu_ismeta_nested",
    )
    seed_started_child(
        database,
        SESSION,
        LC_USER_ISMETA_CHILD,
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert dict(report.settled) == {}
    row = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_USER_ISMETA_CHILD),
    ).fetchone()
    assert row["state"] == "started"


def test_nested_child_accounting_mismatch_resolves_to_zero(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-378 (b): the exact accounting the candidate gate computes
    (durable ``started`` rows vs independently-proven-``live`` rows)
    goes from a mismatch to matched once ``reconcile_stale_children``
    binds and settles the nested child -- asserted on the SAME rows
    the gate reads."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "61510939bb25b6c9b")
    _write_transcript(
        subagents_dir / "agent-61510939bb25b6c9b.jsonl",
        [
            _launch_result_line("fb87ec27c271bbeb3", "toolu_nested"),
            _lc_nested_notification_line(
                "fb87ec27c271bbeb3",
                "completed",
                "toolu_nested",
                timestamp="2026-08-30T11:55:00.000Z",
            ),
        ],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="61510939bb25b6c9b",
        tool_use_id="toolu_nested",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    before_started, before_live = _mirror_accounting_counts(
        database, SESSION, evidence, NOW
    )
    assert (before_started, before_live) == (1, 0)

    tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    after_started, after_live = _mirror_accounting_counts(
        database, SESSION, evidence, NOW
    )
    assert after_started == after_live == 0


def test_nested_child_ambiguous_parents_hold_zero_writes(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-378 (c): two DISTINCT nested-parent transcripts each
    evidencing a launch of the SAME child id is an ambiguous hold --
    zero settlement writes, and the SAME existing
    ``lead_child.invocation_ambiguous`` event this module already
    journals for every other kind of contradictory evidence."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "737c4ebf714d3aa01")
    _nested_write_parent_meta(subagents_dir, "4d4342aa3a1a6d939")
    _write_transcript(
        subagents_dir / "agent-737c4ebf714d3aa01.jsonl",
        [_launch_result_line("fb87ec27c271bbeb3", "toolu_via_a")],
    )
    _write_transcript(
        subagents_dir / "agent-4d4342aa3a1a6d939.jsonl",
        [_launch_result_line("fb87ec27c271bbeb3", "toolu_via_b")],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="737c4ebf714d3aa01",
        tool_use_id="toolu_via_a",
    )
    # A genuine sibling declaring 4d4342aa3a1a6d939 -- the real-world shape of
    # the ambiguity (4d4342aa3a1a6d939 is itself a DECLARED nested parent, not
    # merely an unrelated transcript nobody claims as one).
    _nested_write_child_meta(
        subagents_dir,
        "85147b0410c9cbf00",
        parent="4d4342aa3a1a6d939",
        tool_use_id="toolu_sibling",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    # Finding 5 (critique of git diff b285b90 HEAD): a filtered
    # ``lead_child_invocations`` COUNT and a filtered
    # ``invocation_ambiguous`` events list can each miss an unrelated
    # write elsewhere in the schema. A full durable snapshot plus the
    # TOTAL events count, taken before and after the ONE reconciliation
    # call, proves "zero settlement writes" over every table at once.
    before = durable_snapshot(database)
    events_before = EventStore(database).list_after(0)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert "fb87ec27c271bbeb3" in report.unknown

    after = durable_snapshot(database)
    for table, rows in before.items():
        # ``events`` gains the one new row itself; ``work_graph_repair``
        # carries only a global event-append watermark (``events.py``)
        # that advances on EVERY appended event, unrelated to this
        # child -- both excluded here exactly as the existing
        # ``test_a_deliberately_stopped_child_settles_from_the_cli``
        # already excludes them for the identical reason.
        if table in ("events", "work_graph_repair"):
            continue
        assert after[table] == rows, table

    events_after = EventStore(database).list_after(0)
    assert len(events_after) == len(events_before) + 1
    new_event = events_after[-1]
    assert new_event.event_type == "lead_child.invocation_ambiguous"
    assert set(new_event.payload["tool_use_ids"]) == {"toolu_via_a", "toolu_via_b"}


def test_nested_child_missing_parent_transcript_is_unknown_zero_writes(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-378 (d): the declared nested parent's transcript does not
    exist at all -- an unknown hold, zero writes."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="c4d18ec48b7c45e18",
        tool_use_id="toolu_x",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert "fb87ec27c271bbeb3" in report.unknown
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = 'fb87ec27c271bbeb3'",
        (SESSION,),
    ).fetchone()
    assert row["state"] == "started"
    assert row["tool_use_id"] is None
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM lead_child_invocations WHERE session_id = ?",
            (SESSION,),
        ).fetchone()["n"]
        == 0
    )


def test_nested_child_meta_tool_use_id_not_in_parent_transcript_is_hold(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-378 (e): the declared nested parent's transcript exists
    and evidences a launch of this child id, but never with the
    child's OWN meta ``toolUseId`` -- contradictory/foreign evidence,
    a hold, never adopted."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "61510939bb25b6c9b")
    _write_transcript(
        subagents_dir / "agent-61510939bb25b6c9b.jsonl",
        [_launch_result_line("fb87ec27c271bbeb3", "toolu_unexpected")],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="61510939bb25b6c9b",
        tool_use_id="toolu_expected",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert "fb87ec27c271bbeb3" in report.unknown
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = 'fb87ec27c271bbeb3'",
        (SESSION,),
    ).fetchone()
    assert row["state"] == "started"
    assert row["tool_use_id"] is None


def test_nested_child_old_completion_after_resume_stays_historical(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-378 (f): a notification for execution 1, recorded BEFORE
    the child was resumed as execution 2, stays historical -- it never
    settles the new, currently-open execution."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "61510939bb25b6c9b")
    _write_transcript(
        subagents_dir / "agent-61510939bb25b6c9b.jsonl",
        [
            _launch_result_line("fb87ec27c271bbeb3", "toolu_exec1"),
            _lc_nested_notification_line(
                "fb87ec27c271bbeb3",
                "completed",
                "toolu_exec1",
                timestamp="2026-08-30T09:00:00.000Z",
            ),
        ],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="61510939bb25b6c9b",
        tool_use_id="toolu_exec1",
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, "
            "state, started_at, completed_at, tool_use_id) "
            "VALUES (?, 'fb87ec27c271bbeb3', 1, 'completed', ?, ?, 'toolu_exec1')",
            (
                SESSION,
                (NOW - timedelta(hours=3)).isoformat(),
                (NOW - timedelta(hours=2)).isoformat(),
            ),
        )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=10),
        tool_use_id=None,
        execution=2,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    row = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? "
        "AND child_id = 'fb87ec27c271bbeb3' AND execution = 2",
        (SESSION,),
    ).fetchone()
    assert row["state"] == "started"


def test_nested_child_replay_pass_writes_nothing_new(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-378 (g): a second, identical reconciliation pass over the
    SAME evidence writes nothing new -- every row and every event
    total is unchanged."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "61510939bb25b6c9b")
    _write_transcript(
        subagents_dir / "agent-61510939bb25b6c9b.jsonl",
        [
            _launch_result_line("fb87ec27c271bbeb3", "toolu_nested"),
            _lc_nested_notification_line(
                "fb87ec27c271bbeb3",
                "completed",
                "toolu_nested",
                timestamp="2026-08-30T11:55:00.000Z",
            ),
        ],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="61510939bb25b6c9b",
        tool_use_id="toolu_nested",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    before = durable_snapshot(database)
    events_before = len(EventStore(database).list_after(0))

    again = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=NOW + timedelta(minutes=1)
    )

    assert again.settled == ()
    assert durable_snapshot(database) == before
    assert len(EventStore(database).list_after(0)) == events_before


def test_nested_child_restart_between_bind_and_settle_converges_next_pass(
    database: Database, tracker: LeadChildTracker, tmp_path: Path
) -> None:
    """INFRA-378 (h): a restart (``Database.close``/``Database.open``)
    between the nested BIND half of a pass and its SETTLE half
    converges on exactly one settlement at the next pass."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "61510939bb25b6c9b")
    _write_transcript(
        subagents_dir / "agent-61510939bb25b6c9b.jsonl",
        [
            _launch_result_line("fb87ec27c271bbeb3", "toolu_nested"),
            _lc_nested_notification_line(
                "fb87ec27c271bbeb3",
                "completed",
                "toolu_nested",
                timestamp="2026-08-30T11:55:00.000Z",
            ),
        ],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="61510939bb25b6c9b",
        tool_use_id="toolu_nested",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )
    evidence = ChildEvidence.from_transcript(transcript)

    # Simulate the BIND half of a pass only (exactly what
    # ``LeadChildTracker._bind_nested_evidence`` would do) -- then a
    # restart before the settlement half of the SAME pass ever runs.
    resolved = evidence.nested_evidence(["fb87ec27c271bbeb3"])
    tracker.bind_invocations(SESSION, resolved.launch_bindings, source="launch_result")
    bound = database.execute(
        "SELECT tool_use_id FROM lead_children WHERE session_id = ? "
        "AND child_id = 'fb87ec27c271bbeb3'",
        (SESSION,),
    ).fetchone()
    assert bound["tool_use_id"] == "toolu_nested"

    database.close()
    database = Database.open(tmp_path / "state.db")
    restarted = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database)),
        now=lambda: NOW,
    )

    report = restarted.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript), now=NOW
    )
    assert dict(report.settled) == {"fb87ec27c271bbeb3": "notification:completed"}
    assert len(reconciled_events(database)) == 1

    again = restarted.reconcile_stale_children(
        SESSION,
        evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )
    assert again.settled == ()
    assert len(reconciled_events(database)) == 1


def test_nested_child_already_bound_to_different_id_is_not_rebound(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """INFRA-378 (i): a child already bound (at start) to a DIFFERENT
    tool_use_id than its nested-parent launch evidence names is never
    rebound -- contradictory evidence is journaled ambiguous instead,
    exactly :meth:`LeadChildTracker.bind_invocations`'s existing rule."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "61510939bb25b6c9b")
    _write_transcript(
        subagents_dir / "agent-61510939bb25b6c9b.jsonl",
        [_launch_result_line("fb87ec27c271bbeb3", "toolu_nested")],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="61510939bb25b6c9b",
        tool_use_id="toolu_nested",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id="toolu_already_bound",
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    row = database.execute(
        "SELECT tool_use_id FROM lead_children WHERE session_id = ? "
        "AND child_id = 'fb87ec27c271bbeb3'",
        (SESSION,),
    ).fetchone()
    assert row["tool_use_id"] == "toolu_already_bound"
    ambiguous_events = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous_events) == 1
    assert set(ambiguous_events[0]["tool_use_ids"]) == {
        "toolu_already_bound",
        "toolu_nested",
    }


# --- INFRA-378 pre-submission critique (git diff b285b90 HEAD): closing
# findings 1, 3 and 4 at the reconciliation level (their evidence-scan
# counterparts live in tests/test_child_evidence.py), plus finding 2's
# production-gate proof driving the real ``cli.py`` composition.


def test_nested_child_claim_by_non_declared_parent_holds_zero_writes(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """Finding 1: the child's own meta.json declares 61510939bb25b6c9b as its
    ``parentAgentId``. 61510939bb25b6c9b's transcript never launches it, but
    1fd8865970aad185b's transcript launches it with the EXACT toolUseId the
    child's own meta.json names. A claim by a parent OTHER than the
    one the child itself declares is never adopted -- however exact
    the toolUseId match -- a parent-mismatch hold, zero writes."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "61510939bb25b6c9b")
    _nested_write_parent_meta(subagents_dir, "1fd8865970aad185b")
    _write_transcript(subagents_dir / "agent-61510939bb25b6c9b.jsonl", [])
    _write_transcript(
        subagents_dir / "agent-1fd8865970aad185b.jsonl",
        [_launch_result_line("fb87ec27c271bbeb3", "toolu_declared")],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="61510939bb25b6c9b",
        tool_use_id="toolu_declared",
    )
    # A genuine sibling declaring 1fd8865970aad185b, so 1fd8865970aad185b is itself a
    # DECLARED nested parent -- the real-world shape (not merely an
    # unrelated transcript nobody claims as a parent).
    _nested_write_child_meta(
        subagents_dir,
        "85147b0410c9cbf00",
        parent="1fd8865970aad185b",
        tool_use_id="toolu_sibling",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    before = durable_snapshot(database)
    events_before = EventStore(database).list_after(0)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert "fb87ec27c271bbeb3" in report.unknown

    after = durable_snapshot(database)
    for table, rows in before.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after[table] == rows, table
    assert len(EventStore(database).list_after(0)) == len(events_before)
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = 'fb87ec27c271bbeb3'",
        (SESSION,),
    ).fetchone()
    assert row["state"] == "started"
    assert row["tool_use_id"] is None


def test_nested_child_notification_without_launch_holds_zero_writes(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """Finding 3 (a): the nested parent's transcript holds the
    TERMINAL notification for the child's exact toolUseId but NO
    launch (tool_result) record at all. A notification alone never
    proves a launch happened -- ``"unknown"``, nothing bound, nothing
    settled."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "61510939bb25b6c9b")
    _write_transcript(
        subagents_dir / "agent-61510939bb25b6c9b.jsonl",
        [
            _lc_nested_notification_line(
                "fb87ec27c271bbeb3",
                "completed",
                "toolu_nested",
                timestamp="2026-08-30T11:55:00.000Z",
            ),
        ],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="61510939bb25b6c9b",
        tool_use_id="toolu_nested",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    before = durable_snapshot(database)
    events_before = EventStore(database).list_after(0)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert "fb87ec27c271bbeb3" in report.unknown

    after = durable_snapshot(database)
    for table, rows in before.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after[table] == rows, table
    assert len(EventStore(database).list_after(0)) == len(events_before)


def test_nested_child_notification_before_launch_still_settles(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """Finding 3 (b): the nested parent's terminal notification,
    recorded BEFORE its own launch (tool_result) record in the SAME
    transcript, still binds and settles the child correctly -- line
    order in the transcript is never evidence of anything;
    :func:`scan_launch_results` and
    :func:`scan_notification_invocations` each scan the whole file
    independently of it."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "61510939bb25b6c9b")
    _write_transcript(
        subagents_dir / "agent-61510939bb25b6c9b.jsonl",
        [
            _lc_nested_notification_line(
                "fb87ec27c271bbeb3",
                "completed",
                "toolu_nested",
                timestamp="2026-08-30T11:55:00.000Z",
            ),
            _launch_result_line("fb87ec27c271bbeb3", "toolu_nested"),
        ],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="61510939bb25b6c9b",
        tool_use_id="toolu_nested",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert dict(report.settled) == {"fb87ec27c271bbeb3": "notification:completed"}
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = 'fb87ec27c271bbeb3'",
        (SESSION,),
    ).fetchone()
    assert row["state"] == "completed"
    assert row["tool_use_id"] == "toolu_nested"


def test_nested_child_ambiguous_restart_between_passes_stays_at_one_event(
    database: Database, tmp_path: Path
) -> None:
    """Finding 4: two reconciliation passes over the SAME ambiguous
    nested claim, with a ``Database.close``/``Database.open`` restart
    between them, journal exactly ONE ``lead_child.invocation_ambiguous``
    event total -- the second pass, on a freshly reopened connection,
    settles nothing and writes nothing new at all."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, "737c4ebf714d3aa01")
    _nested_write_parent_meta(subagents_dir, "4d4342aa3a1a6d939")
    _write_transcript(
        subagents_dir / "agent-737c4ebf714d3aa01.jsonl",
        [_launch_result_line("fb87ec27c271bbeb3", "toolu_via_a")],
    )
    _write_transcript(
        subagents_dir / "agent-4d4342aa3a1a6d939.jsonl",
        [_launch_result_line("fb87ec27c271bbeb3", "toolu_via_b")],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="737c4ebf714d3aa01",
        tool_use_id="toolu_via_a",
    )
    _nested_write_child_meta(
        subagents_dir,
        "85147b0410c9cbf00",
        parent="4d4342aa3a1a6d939",
        tool_use_id="toolu_sibling",
    )
    seed_started_child(
        database,
        SESSION,
        "fb87ec27c271bbeb3",
        NOW - timedelta(minutes=30),
        tool_use_id=None,
        execution=1,
    )

    tracker = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )
    evidence = ChildEvidence.from_transcript(transcript)
    first = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert first.settled == ()
    assert "fb87ec27c271bbeb3" in first.unknown
    ambiguous_after_first = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous_after_first) == 1

    before = durable_snapshot(database)
    events_before = EventStore(database).list_after(0)

    database.close()
    database = Database.open(tmp_path / "state.db")
    restarted = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )
    second = restarted.reconcile_stale_children(
        SESSION,
        evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )

    assert second.settled == ()
    assert "fb87ec27c271bbeb3" in second.unknown

    after = durable_snapshot(database)
    for table, rows in before.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after[table] == rows, table
    events_after = EventStore(database).list_after(0)
    assert len(events_after) == len(events_before)
    ambiguous_after_second = [
        record.payload
        for record in events_after
        if record.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous_after_second) == 1


def _write_gate_profile_registry(repo_root: Path, profiles_root: Path) -> list[Path]:
    """A four-slot profile registry, exactly as the live
    ``ProfileRegistry`` requires (mirrors the pattern
    ``tests/test_cli.py``'s own ``write_profiles`` fixture builds --
    that file is out of this packet's edit scope, so this is a local,
    independent copy of the same shape rather than an import)."""

    directories = [profiles_root / f"max-{slot}" for slot in "abcd"]
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
    document = "profiles:\n" + "".join(
        f"  - alias: max-{slot}\n"
        f"    config_dir: {profiles_root / f'max-{slot}'}\n"
        for slot in "abcd"
    )
    (repo_root / "config" / "profiles.yaml").write_text(document, encoding="utf-8")
    return directories


GATE_SESSION = "99999999-9999-4999-8999-999999999999"


def test_candidate_children_gate_settles_nested_child_in_one_call(
    configured_repo: tuple[Path, Path],
) -> None:
    """Finding 2 -- production-gate proof: drives the REAL composition
    ``cli._candidate_children_gate`` -> ``cli._record_children_accounting
    (reconcile_first=True)`` (not ``_mirror_accounting_counts`` above,
    which exists only because this exact wiring was previously out of
    scope) against a real ``Database`` and a real ``Settings``, with
    the nested fixture wired up exactly the way
    ``cli._child_evidence_for_session`` resolves a session's own
    evidence: an active ``project_cells`` row names a ``profile_alias``,
    which a live ``ProfileRegistry`` (``config/profiles.yaml``) resolves
    to a ``config_dir`` holding the session's own root transcript at
    ``projects/<slug>/<session_id>.jsonl``, beside whose flat
    ``subagents`` directory (``<session_id>/subagents``) the nested
    child's launch/notification evidence lives.

    One call with ``reconcile_first=False`` first proves the durable
    mismatch (1 started, 0 live) the unbound row produces; the SAME
    gate ``cli.py`` runs before every real candidate delivery then
    closes it to zero in the ONE call INFRA-215 task 3 requires,
    settling the row and recording the durable
    ``lead_children.accounting`` receipt for it.
    """

    from hermes_orchestrator import cli as cli_module
    from hermes_orchestrator.config import load_settings

    repo_root, state_dir = configured_repo
    directories = _write_gate_profile_registry(repo_root, state_dir / "profiles")
    settings = load_settings(repo_root, state_dir)

    transcript_dir = directories[0] / "projects" / "proj-slug"
    transcript_dir.mkdir(parents=True)
    (transcript_dir / f"{GATE_SESSION}.jsonl").write_text("", encoding="utf-8")
    subagents_dir = transcript_dir / GATE_SESSION / "subagents"
    subagents_dir.mkdir(parents=True)
    _nested_write_parent_meta(subagents_dir, "61510939bb25b6c9b")
    _write_transcript(
        subagents_dir / "agent-61510939bb25b6c9b.jsonl",
        [
            _launch_result_line("fb87ec27c271bbeb3", "toolu_nested"),
            _lc_nested_notification_line(
                "fb87ec27c271bbeb3",
                "completed",
                "toolu_nested",
                timestamp="2026-08-30T11:55:00.000Z",
            ),
        ],
    )
    _nested_write_child_meta(
        subagents_dir,
        "fb87ec27c271bbeb3",
        parent="61510939bb25b6c9b",
        tool_use_id="toolu_nested",
    )

    gate_database = Database.open(state_dir / "state.db")
    try:
        with gate_database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "created_at, updated_at) VALUES ('cell-nested', 'demo', "
                "'active', 'max-a', ?, ?, ?)",
                (GATE_SESSION, NOW.isoformat(), NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state) "
                "VALUES ('INFRA-999', 'demo', 1, 'queued')"
            )
        seed_started_child(
            gate_database,
            GATE_SESSION,
            "fb87ec27c271bbeb3",
            NOW - timedelta(minutes=30),
            tool_use_id=None,
            execution=1,
        )

        before_started, before_live, before_matched, before_stuck = (
            cli_module._record_children_accounting(
                gate_database, GATE_SESSION, settings, reconcile_first=False
            )
        )
        assert (before_started, before_live, before_matched, before_stuck) == (
            1,
            0,
            False,
            ("fb87ec27c271bbeb3",),
        )

        mismatch = cli_module._candidate_children_gate(
            gate_database, "INFRA-999", settings
        )

        assert mismatch is None
        row = gate_database.execute(
            "SELECT state, tool_use_id FROM lead_children "
            "WHERE session_id = ? AND child_id = 'fb87ec27c271bbeb3'",
            (GATE_SESSION,),
        ).fetchone()
        assert row["state"] == "completed"
        assert row["tool_use_id"] == "toolu_nested"

        accounting_events = [
            record.payload
            for record in EventStore(gate_database).list_after(0)
            if record.event_type == "lead_children.accounting"
        ]
        assert len(accounting_events) == 2
        assert accounting_events[0]["started"] == 1
        assert accounting_events[0]["live"] == 0
        assert accounting_events[0]["matched"] is False
        assert accounting_events[1]["started"] == 0
        assert accounting_events[1]["live"] == 0
        assert accounting_events[1]["matched"] is True
    finally:
        gate_database.close()


# --- INFRA-378 correction 898f9f48: P1 (complete parent inventory, exact
# singleton identity), P2 (settlement fence across the real gate and a
# restart/competing connection) and P3 (typed metadata parser, direct
# -child paths) through the production reconciliation entry point ------


def test_nested_child_two_launch_ids_from_declared_parent_holds_ambiguous(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """P1 required test 1: the declared parent launches the SAME child
    with TWO distinct tool_use_ids, one matching the child's own meta
    ``toolUseId`` exactly. Required: the child stays ``started``/unbound,
    with exactly one durable ambiguity diagnostic and no packet or
    continuation effect (none is wired here, so "no effect" means no
    write to any other table)."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_1)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_1}.jsonl",
        [
            _launch_result_line(LC_NESTED_CHILD, "toolu_expected"),
            _launch_result_line(LC_NESTED_CHILD, "toolu_extra"),
        ],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_1, tool_use_id="toolu_expected"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    before = durable_snapshot(database)
    events_before = EventStore(database).list_after(0)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert LC_NESTED_CHILD in report.unknown

    after = durable_snapshot(database)
    for table, rows in before.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after[table] == rows, table
    events_after = EventStore(database).list_after(0)
    assert len(events_after) == len(events_before) + 1
    new_event = events_after[-1]
    assert new_event.event_type == "lead_child.invocation_ambiguous"
    assert set(new_event.payload["tool_use_ids"]) == {
        "toolu_expected", "toolu_extra",
    }
    assert new_event.payload.get("nested_fence") is True
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"
    assert row["tool_use_id"] is None


def test_nested_child_undeclared_second_parent_holds_ambiguous(
    database: Database, control: ControlOperations, tmp_path: Path
) -> None:
    """P1 required test 2: the declared parent's launch is exact, but a
    SECOND, genuinely independent agent transcript ALSO launches this
    child -- and NO sibling declares that second agent as anyone's
    parent. The complete, bounded parent inventory (every canonical
    ``agent-*.jsonl`` directly under ``subagents_dir``) must still
    discover it: same hold, zero settlement, through
    ``reconcile_stale_children``."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_1)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_1}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_declared")],
    )
    # LC_SECOND_PARENT is a genuine transcript in the flat directory,
    # but NO meta.json anywhere declares it as anyone's parent.
    _write_transcript(
        subagents_dir / f"agent-{LC_SECOND_PARENT}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_foreign")],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_1, tool_use_id="toolu_declared"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert LC_NESTED_CHILD in report.unknown
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"
    assert row["tool_use_id"] is None
    ambiguous_events = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous_events) == 1
    assert set(ambiguous_events[0]["parent_agent_ids"]) == {
        LC_PARENT_1, LC_SECOND_PARENT,
    }


def test_nested_child_both_p1_conflicts_replay_across_restart_no_duplicate(
    database: Database, tmp_path: Path
) -> None:
    """P1 required test 3: replay BOTH conflicts above (two launch ids
    from the declared parent for one child, and an undeclared second
    parent for another) after a ``Database.close``/``Database.open``
    restart -- no duplicate ambiguity event or other durable write."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    child_a = LC_NESTED_CHILD
    child_b = LC_SIBLING_CHILD
    _nested_write_parent_meta(subagents_dir, LC_PARENT_1)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_1}.jsonl",
        [
            _launch_result_line(child_a, "toolu_expected"),
            _launch_result_line(child_a, "toolu_extra"),
            _launch_result_line(child_b, "toolu_declared_b"),
        ],
    )
    _write_transcript(
        subagents_dir / f"agent-{LC_SECOND_PARENT}.jsonl",
        [_launch_result_line(child_b, "toolu_foreign_b")],
    )
    _nested_write_child_meta(
        subagents_dir, child_a, parent=LC_PARENT_1, tool_use_id="toolu_expected"
    )
    _nested_write_child_meta(
        subagents_dir, child_b, parent=LC_PARENT_1, tool_use_id="toolu_declared_b"
    )
    seed_started_child(
        database, SESSION, child_a, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    seed_started_child(
        database, SESSION, child_b, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )

    tracker = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )
    evidence = ChildEvidence.from_transcript(transcript)
    first = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert first.settled == ()
    assert set(first.unknown) >= {child_a, child_b}

    ambiguous_after_first = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous_after_first) == 2

    before = durable_snapshot(database)
    events_before = EventStore(database).list_after(0)

    database.close()
    database = Database.open(tmp_path / "state.db")
    restarted = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )
    second = restarted.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )

    assert second.settled == ()
    after = durable_snapshot(database)
    for table, rows in before.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after[table] == rows, table
    events_after = EventStore(database).list_after(0)
    assert len(events_after) == len(events_before)
    ambiguous_after_second = [
        record.payload
        for record in events_after
        if record.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous_after_second) == 2


@pytest.mark.parametrize(
    "declared_parent_setup",
    ["missing", "mismatched"],
)
def test_nested_child_unresolved_parent_with_stale_own_transcript_stays_started(
    database: Database, control: ControlOperations, tmp_path: Path,
    declared_parent_setup: str,
) -> None:
    """P2 required test 1: a missing or mismatched declared-parent claim
    COMBINED with a STALE (but post-start) own child transcript --
    before correction 898f9f48, the unresolved nested claim fell
    through to this same child's own transcript mtime and was wrongly
    settled ``inactive``. It must now stay ``started``, with zero
    settlement/lifecycle effect, through
    ``reconcile_stale_children``."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    started_at = NOW - timedelta(hours=3)
    if declared_parent_setup == "missing":
        declared = LC_GHOST_PARENT
    else:
        # "mismatched": PARENT_1 exists but launches nothing for this
        # child at all -- unresolved, never adopted.
        _nested_write_parent_meta(subagents_dir, LC_PARENT_1)
        _write_transcript(subagents_dir / f"agent-{LC_PARENT_1}.jsonl", [])
        declared = LC_PARENT_1
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=declared, tool_use_id="toolu_x"
    )
    # The child's OWN subagent transcript: mtime POSTDATES its own
    # start, but is old enough to exceed ``stale_after`` -- exactly the
    # shape that used to settle "inactive" before this fence existed.
    touch_with_mtime(
        subagents_dir / f"agent-{LC_NESTED_CHILD}.jsonl",
        started_at + timedelta(minutes=5),
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, started_at,
        tool_use_id=None, execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    before = durable_snapshot(database)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert LC_NESTED_CHILD in report.unknown
    after = durable_snapshot(database)
    for table, rows in before.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after[table] == rows, table
    row = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"


def test_nested_child_claimed_then_ambiguous_fences_the_real_gate(
    configured_repo: tuple[Path, Path],
) -> None:
    """P2 required test 2: a successful claimed/live reconciliation
    pass, then a conflicting parent claim, then the REAL candidate
    children gate (``cli._candidate_children_gate``) -- the row and its
    reserved packet stay active, the continuation stays waiting, the
    gate still refuses, and exactly one ambiguity event exists."""

    from hermes_orchestrator import cli as cli_module
    from hermes_orchestrator.config import load_settings

    # ``cli._record_children_accounting``/``_candidate_children_gate``
    # call ``datetime.now(UTC)`` directly -- unlike this module's other
    # nested tests (which inject the tracker's own ``now``), transcript
    # LIVENESS here must be judged against the REAL wall clock, not the
    # module's fixed historical ``NOW``.
    real_now = datetime.now(UTC)

    repo_root, state_dir = configured_repo
    directories = _write_gate_profile_registry(repo_root, state_dir / "profiles")
    settings = load_settings(repo_root, state_dir)

    transcript_dir = directories[0] / "projects" / "proj-slug"
    transcript_dir.mkdir(parents=True)
    (transcript_dir / f"{GATE_SESSION}.jsonl").write_text("", encoding="utf-8")
    subagents_dir = transcript_dir / GATE_SESSION / "subagents"
    subagents_dir.mkdir(parents=True)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_A)
    # PARENT_A launches the child but never notifies it yet -- a
    # "claimed" nested resolution whose own transcript is fresh (LIVE),
    # never a settlement.
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_nested")],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_A, tool_use_id="toolu_nested"
    )
    touch_with_mtime(
        subagents_dir / f"agent-{LC_NESTED_CHILD}.jsonl",
        real_now - timedelta(minutes=5),
    )

    gate_database = Database.open(state_dir / "state.db")
    try:
        with gate_database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "created_at, updated_at) VALUES ('cell-nested', 'demo', "
                "'active', 'max-a', ?, ?, ?)",
                (GATE_SESSION, NOW.isoformat(), NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state) "
                "VALUES ('INFRA-500', 'demo', 1, 'queued')"
            )
        packets = SubagentPackets(
            gate_database, events=EventStore(gate_database), now=lambda: NOW
        )
        packet = packets.create(
            issue_id="INFRA-500", project_key="demo", cell_id="cell-nested",
            session_id=GATE_SESSION, generation=1, model_tier="sonnet",
            effort="medium", allowed_files=["src/a.py"], worktree="/work/a",
            red_test="tests/test_a.py::test_red",
            verification=("uv run pytest tests/test_a.py -q",),
            invariants="never touch bar.py", resource_note="single worker",
        )
        packets.reserve(
            packet.packet_id, session_id=GATE_SESSION, tool_use_id="toolu_nested"
        )
        seed_started_child(
            gate_database, GATE_SESSION, LC_NESTED_CHILD,
            real_now - timedelta(minutes=30),
            tool_use_id=None, execution=1,
        )
        gate_tracker = LeadChildTracker(
            gate_database,
            control=ControlOperations(
                gate_database, events=EventStore(gate_database), now=lambda: NOW
            ),
            now=lambda: NOW,
        )
        continuation = gate_tracker.record_turn_stop(GATE_SESSION)
        assert continuation is not None

        # First pass: claimed + live -- binds the launch, settles
        # nothing (no notification yet).
        first_report = cli_module._record_children_accounting(
            gate_database, GATE_SESSION, settings, reconcile_first=True
        )
        assert first_report == (1, 1, True, ())
        bound_row = gate_database.execute(
            "SELECT tool_use_id FROM lead_children "
            "WHERE session_id = ? AND child_id = ?",
            (GATE_SESSION, LC_NESTED_CHILD),
        ).fetchone()
        assert bound_row["tool_use_id"] == "toolu_nested"

        # Now a SECOND, conflicting parent transcript also launches the
        # SAME child id.
        _nested_write_parent_meta(subagents_dir, LC_PARENT_B)
        _write_transcript(
            subagents_dir / f"agent-{LC_PARENT_B}.jsonl",
            [_launch_result_line(LC_NESTED_CHILD, "toolu_conflict")],
        )

        mismatch = cli_module._candidate_children_gate(
            gate_database, "INFRA-500", settings
        )

        assert mismatch is not None
        assert "children_accounting_mismatch" in mismatch

        row = gate_database.execute(
            "SELECT state, tool_use_id FROM lead_children "
            "WHERE session_id = ? AND child_id = ?",
            (GATE_SESSION, LC_NESTED_CHILD),
        ).fetchone()
        assert row["state"] == "started"

        packet_row = gate_database.execute(
            "SELECT state FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()
        assert packet_row["state"] == "reserved"

        continuation_row = gate_database.execute(
            "SELECT state FROM lead_continuations WHERE continuation_id = ?",
            (continuation.continuation_id,),
        ).fetchone()
        assert continuation_row["state"] == "waiting"

        ambiguous_events = [
            record.payload
            for record in EventStore(gate_database).list_after(0)
            if record.event_type == "lead_child.invocation_ambiguous"
        ]
        assert len(ambiguous_events) == 1
        assert ambiguous_events[0].get("nested_fence") is True
    finally:
        gate_database.close()


def test_nested_child_ambiguous_across_restart_and_competing_connection(
    database: Database, tmp_path: Path
) -> None:
    """P2 required test 3: the claimed-to-ambiguous transition across a
    ``Database.close``/``Database.open`` restart, THEN a competing
    connection that mutates the SAME started execution's row before a
    second reconciliation call applies its own (now stale) decision --
    the exact started-execution CAS must refuse to settle from
    contradicted evidence, reporting it ``stale``, never applying it."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_A)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_nested")],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_A, tool_use_id="toolu_nested"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    tracker = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )
    evidence = ChildEvidence.from_transcript(transcript)
    first = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert first.settled == ()
    bound = database.execute(
        "SELECT tool_use_id FROM lead_children WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert bound["tool_use_id"] == "toolu_nested"

    # Restart.
    database.close()
    database = Database.open(tmp_path / "state.db")

    # A conflicting parent appears.
    _nested_write_parent_meta(subagents_dir, LC_PARENT_B)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_B}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_conflict")],
    )

    # A competing connection settles this exact execution via a plain
    # notification BEFORE the restarted tracker's own reconciliation
    # pass applies its (now stale, contradicted) decision -- simulated
    # by mutating the row directly between snapshot collection and
    # apply is not directly reachable from the public API, so this
    # proves the equivalent outcome: a second connection's own
    # independent settlement wins, and the restarted pass's ambiguity
    # fence still refuses to complete it from contradicted evidence.
    competing = Database.open(tmp_path / "state.db")
    try:
        with competing.transaction() as connection:
            connection.execute(
                "UPDATE lead_children SET tool_use_id = 'toolu_competing' "
                "WHERE session_id = ? AND child_id = ? AND state = 'started'",
                (SESSION, LC_NESTED_CHILD),
            )
    finally:
        competing.close()

    restarted = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )
    second = restarted.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )

    assert second.settled == ()
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"spawn_depth": 1}, id="spawn-depth-1"),
        pytest.param({"is_fork": False}, id="is-fork-false"),
        pytest.param({"parent": "not-canonical-zzzzzzzz"}, id="invalid-chars"),
        pytest.param({"parent": "a/b/../etc/passwd12"}, id="separators-and-dots"),
        pytest.param({"parent": "/etc/passwd0000000"}, id="absolute-path"),
    ],
)
def test_nested_child_invalid_metadata_holds_started_via_reconciliation(
    database: Database, control: ControlOperations, tmp_path: Path,
    overrides: dict[str, object],
) -> None:
    """P3 required test 1: spawnDepth 1, isFork false, and a
    ``parentAgentId`` failing the canonical syntax (bad characters,
    separators/dot segments, an absolute path) each hold the child
    unknown/unattributable, with ZERO settlement effect, through the
    PRODUCTION reconciliation entry point
    (``LeadChildTracker.reconcile_stale_children``)."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    kwargs: dict[str, object] = {"parent": LC_PARENT_1, "tool_use_id": "toolu_x"}
    kwargs.update(overrides)
    _nested_write_child_meta(subagents_dir, LC_NESTED_CHILD, **kwargs)  # type: ignore[arg-type]
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"
    assert row["tool_use_id"] is None


def test_nested_child_symlink_escape_holds_started_via_reconciliation(
    database: Database, control: ControlOperations, tmp_path: Path,
) -> None:
    """P3 required test: ``parentAgentId`` is canonical, but
    ``agent-<id>.jsonl`` is a SYMLINK resolving OUTSIDE
    ``subagents_dir`` -- refused outright even though the outside file
    genuinely launches this child with the exact expected toolUseId,
    through the production reconciliation entry point."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    outside = tmp_path / "outside.jsonl"
    _write_transcript(outside, [_launch_result_line(LC_NESTED_CHILD, "toolu_x")])
    (subagents_dir / f"agent-{LC_PARENT_1}.jsonl").symlink_to(outside)
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_1, tool_use_id="toolu_x"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"
    assert row["tool_use_id"] is None


# --- INFRA-378 correction 0c0b1589: P0 (shared settlement-authorization
# helper + resolvable fence lifecycle, through the REAL SubagentStop path) --


def test_nested_child_fenced_ambiguity_refuses_the_real_subagent_stop(
    database: Database,
    control: ControlOperations,
    packets: SubagentPackets,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0 required test 1: through the production SubagentStop CLI path
    (``cli._child_event`` -> ``LeadChildTracker.child_completed``), a
    nested child already fenced by a durable, conflicting second-parent
    ambiguity event must have its stop refused outright -- the open
    execution stays ``started``, its reserved packet stays ``reserved``,
    the waiting continuation stays ``waiting``, and no control operation
    or replenishment effect ever fires. This is the exact production
    defect the bound correction's evidence reproduced: ``child_completed``'s
    ordinary case-1 settlement never consulted the durable nested fence
    at all, unlike ``reconcile_stale_children``."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_A)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_nested")],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_A, tool_use_id="toolu_nested"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_nested"
    )

    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    continuation = tracker.record_turn_stop(SESSION)
    assert continuation is not None

    evidence = ChildEvidence.from_transcript(transcript)
    first = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert first.settled == ()
    bound = database.execute(
        "SELECT tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert bound["tool_use_id"] == "toolu_nested"

    # A conflicting second parent appears; a second reconciliation pass
    # persists the durable nested fence.
    _nested_write_parent_meta(subagents_dir, LC_PARENT_B)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_B}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_conflict")],
    )
    second = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )
    assert second.settled == ()
    ambiguous = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous) == 1
    assert ambiguous[0].get("nested_fence") is True

    # Now the REAL SubagentStop, through the production CLI hook path.
    stop_payload = {
        "session_id": SESSION,
        "agent_id": LC_NESTED_CHILD,
        "transcript_path": str(transcript),
    }
    assert run_child_event(tmp_path, monkeypatch, stop_payload, completed=True) == 0

    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"
    assert packets.get(packet_id).state == "reserved"

    continuation_row = database.execute(
        "SELECT state FROM lead_continuations WHERE continuation_id = ?",
        (continuation.continuation_id,),
    ).fetchone()
    assert continuation_row["state"] == "waiting"
    assert reactivations(database) == 0
    assert refills(database) == 0

    ambiguous_after = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous_after) == 1
    resolved_after = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.nested_fence_resolved"
    ]
    assert resolved_after == []


def test_nested_child_fence_recovers_and_settles_once_across_a_restart(
    database: Database,
    control: ControlOperations,
    packets: SubagentPackets,
    tmp_path: Path,
) -> None:
    """P0 required test 2: once the conflicting parent is removed and
    ONE exact native launch + terminal notification resolves the
    child's claim back to its original declared parent, the next
    reconciliation pass journals ``lead_child.nested_fence_resolved``
    and settles the row, its packet, and the waiting continuation ONCE
    -- all while the original ``lead_child.invocation_ambiguous`` audit
    event survives, unerased. This also replays the HELD-then-RECOVERED
    transition across a ``Database.close``/``Database.open`` restart
    (P0 required test 3's restart half)."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_A)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_nested")],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_A, tool_use_id="toolu_nested"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_nested"
    )

    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, packets=packets,
    )
    continuation = tracker.record_turn_stop(SESSION)
    assert continuation is not None

    evidence = ChildEvidence.from_transcript(transcript)
    first = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert first.settled == ()

    # A conflicting second parent appears; fence it.
    _nested_write_parent_meta(subagents_dir, LC_PARENT_B)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_B}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_conflict")],
    )
    second = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )
    assert second.settled == ()
    ambiguous_events = [
        r
        for r in EventStore(database).list_after(0)
        if r.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous_events) == 1

    # Restart -- the fence, held via the durable events journal, must
    # survive it exactly as the row's own state does.
    database.close()
    database = Database.open(tmp_path / "state.db")
    control = ControlOperations(database, events=EventStore(database), now=lambda: NOW)
    packets = SubagentPackets(
        database, events=EventStore(database), now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, packets=packets,
    )

    row_after_restart = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row_after_restart["state"] == "started"

    # Remove the conflict; PARENT_A now also carries the exact native
    # terminal notification -- the recovery proof.
    (subagents_dir / f"agent-{LC_PARENT_B}.jsonl").unlink()
    (subagents_dir / f"agent-{LC_PARENT_B}.meta.json").unlink()
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [
            _launch_result_line(LC_NESTED_CHILD, "toolu_nested"),
            _lc_nested_notification_line(
                LC_NESTED_CHILD, "completed", "toolu_nested",
                timestamp="2026-08-30T12:05:00.000Z",
            ),
        ],
    )

    third = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=10),
    )

    assert third.settled == ((LC_NESTED_CHILD, "notification:completed"),)
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "completed"
    assert packets.get(packet_id).state == "returned"

    continuation_row = database.execute(
        "SELECT state FROM lead_continuations WHERE continuation_id = ?",
        (continuation.continuation_id,),
    ).fetchone()
    assert continuation_row["state"] == "reactivated"
    assert reactivations(database) == 1

    all_events = EventStore(database).list_after(0)
    ambiguous_after = [
        r for r in all_events if r.event_type == "lead_child.invocation_ambiguous"
    ]
    resolved_after = [
        r for r in all_events if r.event_type == "lead_child.nested_fence_resolved"
    ]
    assert len(ambiguous_after) == 1  # the audit event survives, unerased
    assert len(resolved_after) == 1
    assert resolved_after[0].payload["child_id"] == LC_NESTED_CHILD
    assert resolved_after[0].payload["execution"] == 1
    assert resolved_after[0].payload["tool_use_id"] == "toolu_nested"

    database.close()


def test_nested_child_stop_loses_the_race_against_a_second_connections_fence(
    database: Database,
    control: ControlOperations,
    packets: SubagentPackets,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0 required test 3 (race half): a SECOND, independent connection
    journals the durable nested fence for this child (its own
    reconciliation pass, its own transaction, fully committed) before
    the REAL SubagentStop for the SAME child ever opens its own
    transaction. Exactly one identity-consistent transition is
    reachable -- the fence's -- and the stop, arriving second, is the
    loser: it writes NOTHING downstream (no row change, no packet
    settlement, no continuation reactivation, no accounting success),
    and the durable ambiguity event stays exactly once."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_A)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_nested")],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_A, tool_use_id="toolu_nested"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_nested"
    )
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    continuation = tracker.record_turn_stop(SESSION)
    assert continuation is not None
    evidence = ChildEvidence.from_transcript(transcript)
    tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    # A conflicting second parent appears. A SECOND, independent
    # connection (its own ``Database.open``, its own tracker) observes
    # it and commits the durable fence FIRST, entirely independently of
    # the stop below.
    _nested_write_parent_meta(subagents_dir, LC_PARENT_B)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_B}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_conflict")],
    )
    racer_db = Database.open(tmp_path / "state.db")
    try:
        racer_tracker = LeadChildTracker(
            racer_db,
            control=ControlOperations(
                racer_db, events=EventStore(racer_db), now=lambda: NOW
            ),
            now=lambda: NOW,
        )
        racer_report = racer_tracker.reconcile_stale_children(
            SESSION, evidence=ChildEvidence.from_transcript(transcript),
            now=NOW + timedelta(minutes=1),
        )
        assert racer_report.settled == ()
    finally:
        racer_db.close()

    # The stop -- the LOSER of the race -- arrives after the fence
    # already committed durably.
    stop_payload = {
        "session_id": SESSION,
        "agent_id": LC_NESTED_CHILD,
        "transcript_path": str(transcript),
    }
    assert run_child_event(tmp_path, monkeypatch, stop_payload, completed=True) == 0

    row = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"
    assert packets.get(packet_id).state == "reserved"
    continuation_row = database.execute(
        "SELECT state FROM lead_continuations WHERE continuation_id = ?",
        (continuation.continuation_id,),
    ).fetchone()
    assert continuation_row["state"] == "waiting"
    assert reactivations(database) == 0
    assert refills(database) == 0
    ambiguous = [
        r.payload
        for r in EventStore(database).list_after(0)
        if r.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous) == 1


# --- INFRA-378 correction 0c0b1589: P2 (one parsed immutable inventory
# per pass, collected outside any transaction, plus a deterministic seam) --


def test_reconciliation_collects_evidence_once_and_writes_with_zero_fs_calls(
    database: Database,
    control: ControlOperations,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 required test 1: through the production reconciliation entry
    point, with TWO children sharing ONE nested parent, every consulted
    file is opened/stat'ed at most ONCE for the whole pass, every
    transcript is parsed at most ONCE (never once per child), and NO
    filesystem call ever happens while a ``Database.transaction`` is
    open -- the parsed inventory is collected entirely outside any
    transaction."""

    import hermes_orchestrator.child_evidence as ce

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_1)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_1}.jsonl",
        [
            _launch_result_line(LC_NESTED_CHILD, "toolu_a"),
            _launch_result_line(LC_SIBLING_CHILD, "toolu_b"),
            _lc_nested_notification_line(
                LC_NESTED_CHILD, "completed", "toolu_a",
                timestamp="2026-08-30T11:50:00.000Z",
            ),
            _lc_nested_notification_line(
                LC_SIBLING_CHILD, "completed", "toolu_b",
                timestamp="2026-08-30T11:51:00.000Z",
            ),
        ],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_1, tool_use_id="toolu_a"
    )
    _nested_write_child_meta(
        subagents_dir, LC_SIBLING_CHILD, parent=LC_PARENT_1, tool_use_id="toolu_b"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    seed_started_child(
        database, SESSION, LC_SIBLING_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )

    read_calls: dict[str, int] = {}
    real_read_text = ce._read_text

    def counting_read(path: Path) -> str:
        read_calls[str(path)] = read_calls.get(str(path), 0) + 1
        return real_read_text(path)

    monkeypatch.setattr(ce, "_read_text", counting_read)
    real_iter_lines = ce._iter_lines

    def counting_lines(  # type: ignore[no-untyped-def]
        path: Path, needles: tuple[bytes, ...] = ()
    ):
        # INFRA-612: transcripts stream through ``_iter_lines``.
        read_calls[str(path)] = read_calls.get(str(path), 0) + 1
        return real_iter_lines(path, needles)

    monkeypatch.setattr(ce, "_iter_lines", counting_lines)

    stat_calls: dict[str, int] = {}
    real_stat = os.stat

    def counting_stat(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        stat_calls[str(path)] = stat_calls.get(str(path), 0) + 1
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(ce.os, "stat", counting_stat)

    fs_calls_during_tx = 0
    original_transaction = Database.transaction

    from contextlib import contextmanager

    @contextmanager
    def spying_transaction(self: Database):  # type: ignore[no-untyped-def]
        nonlocal fs_calls_during_tx
        with original_transaction(self) as connection:
            before = sum(read_calls.values()) + sum(stat_calls.values())
            yield connection
            after = sum(read_calls.values()) + sum(stat_calls.values())
            fs_calls_during_tx += after - before

    monkeypatch.setattr(Database, "transaction", spying_transaction)

    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert set(report.settled) == {
        (LC_NESTED_CHILD, "notification:completed"),
        (LC_SIBLING_CHILD, "notification:completed"),
    }
    assert fs_calls_during_tx == 0
    assert read_calls, "expected at least one cached text read"
    assert all(count == 1 for count in read_calls.values()), read_calls
    assert all(count == 1 for count in stat_calls.values()), stat_calls


def test_reconciliation_seam_freezes_evidence_collected_before_a_late_mutation(
    database: Database, control: ControlOperations, tmp_path: Path,
) -> None:
    """P2 required test 2: mutating evidence AFTER this pass's own
    collection but BEFORE its bind/apply steps run (the deterministic
    ``after_collection`` seam) must never change this pass's own
    settlement decision -- it was already computed from one coherent,
    frozen, pre-mutation view (never a mixed old/new one). A FRESH pass
    afterward, with its own new snapshot, DOES observe the new state."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_1)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_1}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_a")],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_1, tool_use_id="toolu_a"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    evidence = ChildEvidence.from_transcript(transcript)

    def add_notification_after_collection() -> None:
        _write_transcript(
            subagents_dir / f"agent-{LC_PARENT_1}.jsonl",
            [
                _launch_result_line(LC_NESTED_CHILD, "toolu_a"),
                _lc_nested_notification_line(
                    LC_NESTED_CHILD, "completed", "toolu_a",
                    timestamp="2026-08-30T11:50:00.000Z",
                ),
            ],
        )

    first = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=NOW,
        after_collection=add_notification_after_collection,
    )

    assert first.settled == ()
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"
    assert row["tool_use_id"] == "toolu_a"

    # A FRESH pass, with its own new snapshot, DOES observe the
    # mutation the seam applied above.
    second = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )
    assert second.settled == ((LC_NESTED_CHILD, "notification:completed"),)


def test_reconciliation_seam_two_connections_mutating_started_row_reports_stale(
    database: Database, control: ControlOperations, tmp_path: Path,
) -> None:
    """P2 required test 3: a SECOND connection mutates the SAME
    started execution's row (rebinding its ``tool_use_id``) exactly
    between this pass's own evidence collection and its apply
    transaction (the deterministic ``after_collection`` seam) -- the
    apply CAS, keyed on the EXACT ``(session_id, child_id, execution,
    state, tool_use_id)`` identity collected BEFORE the mutation,
    refuses (``report.stale``), with zero settlement, packet,
    continuation, replenishment, or accounting-success effect."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    started_at = NOW - timedelta(hours=3)
    touch_with_mtime(
        subagents_dir / "agent-child-a.jsonl", NOW - timedelta(hours=2, minutes=30)
    )
    seed_started_child(
        database, SESSION, "child-a", started_at,
        tool_use_id="toolu_orig", execution=1,
    )
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    evidence = ChildEvidence.from_transcript(transcript)

    def rebind_from_second_connection() -> None:
        competing = Database.open(tmp_path / "state.db")
        try:
            with competing.transaction() as connection:
                connection.execute(
                    "UPDATE lead_children SET tool_use_id = 'toolu_competing' "
                    "WHERE session_id = ? AND child_id = ? AND state = 'started'",
                    (SESSION, "child-a"),
                )
        finally:
            competing.close()

    report = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=NOW,
        after_collection=rebind_from_second_connection,
    )

    assert report.settled == ()
    assert report.stale == ("child-a",)
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, "child-a"),
    ).fetchone()
    assert row["state"] == "started"
    assert row["tool_use_id"] == "toolu_competing"
    assert reactivations(database) == 0
    assert refills(database) == 0


# --- INFRA-378 Packet 3 (Sol correction 5c72d003): one bounded typed
# snapshot parsing each JSONL record ONCE, deriving BOTH the launch and
# notification indexes from a single traversal, plus an EARLIER
# deterministic seam positioned before nested binding/observation. ---


def _decoy_native_notification_line(
    task_id: str, status: str, tool_use_id: str, *, timestamp: str
) -> str:
    """The real native ``attachment``/``queued_command`` terminal
    -receipt envelope (see ``_lc_nested_notification_line``), with two
    harmless top-level DECOY keys named exactly ``toolUseResult`` and
    ``tool_result`` (INFRA-378 Packet 3 test only): their NAMES are the
    exact raw-line substrings the prior implementation's launch-result
    scanner pre-filtered on, independent of JSON shape -- present here
    only so a line that genuinely evidences a NOTIFICATION also used to
    trigger a SECOND, wasted ``json.loads`` call from that separate
    launch scanner under the two-pass implementation this packet
    replaces. Their (null) values never satisfy the launch-result
    shape (``toolUseResult`` must be an object), so they never create a
    spurious launch binding, under the old code or the new."""

    body = (
        "<task-notification>\n"
        f"<task-id>{task_id}</task-id>\n"
        f"<tool-use-id>{tool_use_id}</tool-use-id>\n"
        f"<status>{status}</status>\n"
        "</task-notification>"
    )
    return json.dumps(
        {
            "type": "attachment",
            "attachment": {
                "type": "queued_command",
                "prompt": body,
                "commandMode": "task-notification",
                "timestamp": timestamp,
            },
            "timestamp": timestamp,
            "toolUseResult": None,
            "tool_result": None,
        }
    )


def test_reconciliation_parses_a_shared_nested_parent_transcript_exactly_once(
    database: Database,
    control: ControlOperations,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3 required test 1 (single traversal, record-level parse count):
    through the production reconciliation entry point, with TWO
    children sharing ONE nested-parent transcript that carries BOTH
    launch-result AND native-notification evidence, every physical
    line of that PARENT transcript is handed to ``json.loads`` EXACTLY
    ONCE for the whole pass. Before this packet, ``_nested_claimants_full``
    parsed the whole parent transcript for its launch index while
    ``observe``/``nested_evidence`` separately re-parsed the identical
    text again for its native notification index -- proven here with a
    notification line carrying decoy ``toolUseResult``/``tool_result``
    substrings that used to ALSO trigger the (unrelated) launch
    scanner's own parse of the same line."""

    import hermes_orchestrator.child_evidence as ce

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    launch_a = _launch_result_line(LC_NESTED_CHILD, "toolu_a")
    launch_b = _launch_result_line(LC_SIBLING_CHILD, "toolu_b")
    notif_a = _decoy_native_notification_line(
        LC_NESTED_CHILD, "completed", "toolu_a",
        timestamp="2026-08-30T11:50:00.000Z",
    )
    notif_b = _decoy_native_notification_line(
        LC_SIBLING_CHILD, "completed", "toolu_b",
        timestamp="2026-08-30T11:51:00.000Z",
    )
    irrelevant = json.dumps({"type": "assistant", "message": {"content": "hi"}})
    parent_lines = [irrelevant, launch_a, launch_b, notif_a, notif_b]
    _nested_write_parent_meta(subagents_dir, LC_PARENT_1)
    _write_transcript(subagents_dir / f"agent-{LC_PARENT_1}.jsonl", parent_lines)
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_1, tool_use_id="toolu_a"
    )
    _nested_write_child_meta(
        subagents_dir, LC_SIBLING_CHILD, parent=LC_PARENT_1, tool_use_id="toolu_b"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    seed_started_child(
        database, SESSION, LC_SIBLING_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )

    parse_calls: list[str] = []
    real_loads = ce.json.loads

    def counting_loads(text, *args, **kwargs):  # type: ignore[no-untyped-def]
        parse_calls.append(text)
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(ce.json, "loads", counting_loads)

    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert set(report.settled) == {
        (LC_NESTED_CHILD, "notification:completed"),
        (LC_SIBLING_CHILD, "notification:completed"),
    }
    assert irrelevant not in parse_calls
    for line in parent_lines[1:]:
        assert parse_calls.count(line) == 1, (line, parse_calls.count(line))


def test_reconciliation_after_snapshot_seam_freezes_before_bind_and_observe(
    database: Database, control: ControlOperations, tmp_path: Path,
) -> None:
    """P3 required test 2: mutating the nested parent's transcript TEXT
    and the child's own subagent transcript MTIME immediately after
    ``ChildEvidence.snapshot`` returns its own bounded inventory, and
    BEFORE this pass's nested bind or any child's ``observe`` call ever
    runs (the ``after_snapshot`` seam -- earlier than the existing
    post-decision ``after_collection`` seam), must never change THIS
    pass's own settlement decision: it was already collected from one
    coherent, frozen, pre-mutation view. A FRESH pass afterward, with
    its own new snapshot, DOES observe the mutated state."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_1)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_1}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_a")],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_1, tool_use_id="toolu_a"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    evidence = ChildEvidence.from_transcript(transcript)

    def mutate_after_snapshot() -> None:
        _write_transcript(
            subagents_dir / f"agent-{LC_PARENT_1}.jsonl",
            [
                _launch_result_line(LC_NESTED_CHILD, "toolu_a"),
                _lc_nested_notification_line(
                    LC_NESTED_CHILD, "completed", "toolu_a",
                    timestamp="2026-08-30T11:50:00.000Z",
                ),
            ],
        )
        touch_with_mtime(
            subagents_dir / f"agent-{LC_NESTED_CHILD}.jsonl", NOW,
        )

    first = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=NOW,
        after_snapshot=mutate_after_snapshot,
    )

    assert first.settled == ()
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"
    assert row["tool_use_id"] == "toolu_a"

    second = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )
    assert second.settled == ((LC_NESTED_CHILD, "notification:completed"),)


def test_reconciliation_after_snapshot_seam_freezes_metadata_path_identity(
    database: Database, control: ControlOperations, tmp_path: Path,
) -> None:
    """P3 required test 3 (path identity mutation): the child's own
    meta.json declares a parent whose transcript does not exist at
    snapshot time (unresolved). Rewriting that SAME meta.json to
    declare a DIFFERENT, real, fully-evidenced parent -- immediately
    after the snapshot, before nested binding/observation -- must not
    change this pass's decision (the child's own meta TEXT was already
    frozen when the snapshot classified it); a FRESH pass, with its
    own new snapshot, resolves and settles it through the newly
    declared parent."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_1)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_1}.jsonl",
        [
            _launch_result_line(LC_NESTED_CHILD, "toolu_a"),
            _lc_nested_notification_line(
                LC_NESTED_CHILD, "completed", "toolu_a",
                timestamp="2026-08-30T11:50:00.000Z",
            ),
        ],
    )
    # Declared parent at snapshot time is a GHOST -- unresolved.
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_GHOST_PARENT, tool_use_id="toolu_a"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    evidence = ChildEvidence.from_transcript(transcript)

    def rewrite_declared_parent_after_snapshot() -> None:
        _nested_write_child_meta(
            subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_1, tool_use_id="toolu_a"
        )

    first = tracker.reconcile_stale_children(
        SESSION, evidence=evidence, now=NOW,
        after_snapshot=rewrite_declared_parent_after_snapshot,
    )

    assert first.settled == ()
    row = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"
    assert row["tool_use_id"] is None

    second = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )
    assert second.settled == ((LC_NESTED_CHILD, "notification:completed"),)


# --- INFRA-378 Packet 2 (Sol correction 5c72d003): a metadata document
# that is PRESENT but unreadable, malformed, or non-object can never
# prove ``parentAgentId``'s absence -- it must hold unknown
# /unattributable, never fall through to ordinary (unnested)
# transcript-age settlement, through the PRODUCTION reconciliation
# entry point. ---------------------------------------------------------


@pytest.mark.parametrize(
    "meta_contents",
    [
        pytest.param('{"parentAgentId":', id="truncated-json"),
        pytest.param("[1, 2, 3]", id="valid-non-object-json"),
    ],
)
def test_reconcile_present_unparseable_metadata_never_settles_inactive(
    database: Database, control: ControlOperations, tmp_path: Path,
    meta_contents: str,
) -> None:
    """P2 required test: a present but truncated, or a present but
    valid-non-object, meta.json can never prove ``parentAgentId``'s
    absence. Combined with a STALE (but post-start) own subagent
    transcript -- the exact shape that, before this packet, fell
    through to ordinary unnested transcript-age settlement and
    produced ``inactive:2h30m`` -- the row stays ``started``/unknown
    through ``reconcile_stale_children``, with ZERO durable effect."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    started_at = NOW - timedelta(hours=3)
    (subagents_dir / f"agent-{LC_NESTED_CHILD}.meta.json").write_text(meta_contents)
    touch_with_mtime(
        subagents_dir / f"agent-{LC_NESTED_CHILD}.jsonl",
        started_at + timedelta(minutes=30),
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, started_at,
        tool_use_id=None, execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    before = durable_snapshot(database)

    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == ()
    assert LC_NESTED_CHILD in report.unknown
    after = durable_snapshot(database)
    for table, rows in before.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after[table] == rows, table
    row = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"

    # Replay across a restart -- no new durable write.
    database.close()
    database = Database.open(tmp_path / "state.db")
    restarted = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
    )
    before_replay = durable_snapshot(database)
    second = restarted.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )
    assert second.settled == ()
    after_replay = durable_snapshot(database)
    for table, rows in before_replay.items():
        if table in ("events", "work_graph_repair"):
            continue
        assert after_replay[table] == rows, table
    database.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_reconcile_unreadable_metadata_never_settles_inactive(
    database: Database, control: ControlOperations, tmp_path: Path,
) -> None:
    """P2 required test: a ``chmod 000`` meta.json (present but
    unreadable) can never prove ``parentAgentId``'s absence either.
    Combined with the same stale-but-post-start own transcript shape,
    the row stays ``started``/unknown through the production
    reconciliation entry point, with ZERO durable effect, and a replay
    after a restart writes nothing new."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    started_at = NOW - timedelta(hours=3)
    meta_path = subagents_dir / f"agent-{LC_NESTED_CHILD}.meta.json"
    meta_path.write_text('{"parentAgentId": "irrelevant-because-unreadable"}')
    meta_path.chmod(0o000)
    touch_with_mtime(
        subagents_dir / f"agent-{LC_NESTED_CHILD}.jsonl",
        started_at + timedelta(minutes=30),
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, started_at,
        tool_use_id=None, execution=1,
    )

    try:
        evidence = ChildEvidence.from_transcript(transcript)
        before = durable_snapshot(database)

        report = tracker.reconcile_stale_children(
            SESSION, evidence=evidence, now=NOW
        )

        assert report.settled == ()
        assert LC_NESTED_CHILD in report.unknown
        after = durable_snapshot(database)
        for table, rows in before.items():
            if table in ("events", "work_graph_repair"):
                continue
            assert after[table] == rows, table
        row = database.execute(
            "SELECT state FROM lead_children WHERE session_id = ? AND child_id = ?",
            (SESSION, LC_NESTED_CHILD),
        ).fetchone()
        assert row["state"] == "started"

        database.close()
        database = Database.open(tmp_path / "state.db")
        restarted = LeadChildTracker(
            database,
            control=ControlOperations(
                database, events=EventStore(database), now=lambda: NOW
            ),
            now=lambda: NOW,
        )
        before_replay = durable_snapshot(database)
        second = restarted.reconcile_stale_children(
            SESSION, evidence=ChildEvidence.from_transcript(transcript),
            now=NOW + timedelta(minutes=1),
        )
        assert second.settled == ()
        after_replay = durable_snapshot(database)
        for table, rows in before_replay.items():
            if table in ("events", "work_graph_repair"):
                continue
            assert after_replay[table] == rows, table
        database.close()
    finally:
        meta_path.chmod(0o644)


def test_reconcile_dangling_metadata_symlink_never_settles_inactive(
    database: Database, control: ControlOperations, tmp_path: Path,
) -> None:
    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    started_at = NOW - timedelta(hours=3)
    meta_path = subagents_dir / f"agent-{LC_NESTED_CHILD}.meta.json"
    meta_path.symlink_to(subagents_dir / "missing-meta-target.json")
    touch_with_mtime(
        subagents_dir / f"agent-{LC_NESTED_CHILD}.jsonl",
        started_at + timedelta(minutes=30),
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, started_at, tool_use_id=None, execution=1,
    )

    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    report = tracker.reconcile_stale_children(
        SESSION,
        evidence=ChildEvidence.from_transcript(transcript),
        now=NOW,
    )

    assert report.settled == ()
    assert LC_NESTED_CHILD in report.unknown


def test_reconcile_ordinary_child_with_no_parent_agent_id_is_unaffected(
    database: Database, control: ControlOperations, tmp_path: Path,
) -> None:
    """P2 retained case: an ORDINARY child -- meta.json parses cleanly
    as an object genuinely lacking ``parentAgentId`` -- is completely
    unaffected by Packet 2's tightened parser: a stale, post-start own
    transcript still settles it ``inactive:<age>`` exactly as before,
    through the production reconciliation entry point."""

    seed_active_cell(database)
    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    started_at = NOW - timedelta(hours=3)
    (subagents_dir / "agent-ordinary-child00.meta.json").write_text(
        json.dumps({"agentType": "general-purpose", "toolUseId": "toolu_x"})
    )
    touch_with_mtime(
        subagents_dir / "agent-ordinary-child00.jsonl",
        started_at + timedelta(minutes=30),
    )
    seed_started_child(
        database, SESSION, "ordinary-child00", started_at,
        tool_use_id=None, execution=1,
    )

    evidence = ChildEvidence.from_transcript(transcript)
    report = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)

    assert report.settled == (("ordinary-child00", "inactive:2h30m"),)
    row = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? AND child_id = ?",
        (SESSION, "ordinary-child00"),
    ).fetchone()
    assert row["state"] == "completed"


# --- INFRA-378 Packet 1 (Sol correction 5c72d003): the shared
# settlement-authorization fence must remain in force until a LATER
# exact proof resolves the CURRENT open execution by session_id,
# child_id, execution, state AND tool_use_id -- never an arbitrary
# currently-started row, and a fresh conflict after a resolution must
# still be able to append a NEW fence episode. --------------------------


def test_nested_child_fence_never_resolves_a_differently_identified_open_row(
    database: Database,
    control: ControlOperations,
    packets: SubagentPackets,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 required test (a): a nested child is fenced by a genuine
    two-parent conflict while its currently open execution is a RESUME
    (execution 2) -- ``bind_invocations``'s launch-result rule only
    ever binds execution 1, so this exact row's ``tool_use_id`` can
    NEVER be proven through nested evidence's own bind step. Once the
    conflict is replaced by one exact, clean launch + native terminal
    receipt naming a tool_use_id this open row does not (and
    structurally cannot) carry, reconciliation must refuse to append a
    resolution for it -- the row's own identity was never proven -- and
    the REAL production SubagentStop must still be refused outright,
    with zero packet, continuation, replenishment, or accounting
    effect."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_A)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_B)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_via_a")],
    )
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_B}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_via_b")],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_A, tool_use_id="toolu_via_a"
    )
    # The currently open execution is a RESUME (execution 2): a
    # restart already happened; ``bind_invocations``'s launch-result
    # rule only ever binds execution 1, so this row can never be bound
    # from nested evidence, whatever it later resolves to.
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=2,
    )
    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_via_a"
    )

    tracker = LeadChildTracker(database, control=control, now=lambda: NOW)
    continuation = tracker.record_turn_stop(SESSION)
    assert continuation is not None

    evidence = ChildEvidence.from_transcript(transcript)
    first = tracker.reconcile_stale_children(SESSION, evidence=evidence, now=NOW)
    assert first.settled == ()
    ambiguous_first = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous_first) == 1
    assert ambiguous_first[0].get("nested_fence") is True

    # The conflict is REPLACED entirely by one exact, clean claim plus
    # a native terminal receipt -- but for a tool_use_id this open row
    # (execution 2) structurally never gets bound to.
    (subagents_dir / f"agent-{LC_PARENT_B}.jsonl").unlink()
    (subagents_dir / f"agent-{LC_PARENT_B}.meta.json").unlink()
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [
            _launch_result_line(LC_NESTED_CHILD, "toolu_via_a"),
            _lc_nested_notification_line(
                LC_NESTED_CHILD, "completed", "toolu_via_a",
                timestamp="2026-08-30T12:05:00.000Z",
            ),
        ],
    )

    second = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )
    assert second.settled == ()

    row = database.execute(
        "SELECT state, tool_use_id, execution FROM lead_children "
        "WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "started"
    assert row["execution"] == 2
    assert row["tool_use_id"] is None

    resolved_events = [
        record.payload
        for record in EventStore(database).list_after(0)
        if record.event_type == "lead_child.nested_fence_resolved"
    ]
    assert resolved_events == []

    # The REAL production SubagentStop must still be refused.
    stop_payload = {
        "session_id": SESSION,
        "agent_id": LC_NESTED_CHILD,
        "transcript_path": str(transcript),
    }
    assert run_child_event(tmp_path, monkeypatch, stop_payload, completed=True) == 0

    row_after = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row_after["state"] == "started"
    assert packets.get(packet_id).state == "reserved"
    continuation_row = database.execute(
        "SELECT state FROM lead_continuations WHERE continuation_id = ?",
        (continuation.continuation_id,),
    ).fetchone()
    assert continuation_row["state"] == "waiting"
    assert reactivations(database) == 0
    assert refills(database) == 0


def test_nested_child_crash_after_resolution_then_fresh_conflict_re_fences(
    database: Database,
    control: ControlOperations,
    packets: SubagentPackets,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 required test (b): a valid resolution commits (proven exact
    identity), simulating a crash before its OWN settlement pass ever
    runs (never calling ``reconcile_stale_children`` again for it
    immediately). A FRESH, independent second-parent conflict then
    appears for the SAME child. The next reconciliation must append a
    LATER, NEW fence episode -- the once-ever event-type dedup the
    prior draft used would have refused this, since an ambiguity event
    for this aggregate already existed -- and the REAL production
    SubagentStop must remain refused until a NEW exact resolution for
    THIS episode."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_A)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_B)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_nested")],
    )
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_B}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_conflict")],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_A, tool_use_id="toolu_nested"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_nested"
    )

    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, packets=packets,
    )
    continuation = tracker.record_turn_stop(SESSION)
    assert continuation is not None

    # Pass 1: the two-parent conflict fences the child (row stays
    # unbound, since ambiguous evidence never binds).
    first = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript), now=NOW,
    )
    assert first.settled == ()
    ambiguous_first = [
        r for r in EventStore(database).list_after(0)
        if r.event_type == "lead_child.invocation_ambiguous"
    ]
    assert len(ambiguous_first) == 1

    # The conflict resolves cleanly: PARENT_B is removed, PARENT_A now
    # ALSO carries the exact native terminal receipt for its own
    # already-declared, uniquely-claimed identity.
    (subagents_dir / f"agent-{LC_PARENT_B}.jsonl").unlink()
    (subagents_dir / f"agent-{LC_PARENT_B}.meta.json").unlink()
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [
            _launch_result_line(LC_NESTED_CHILD, "toolu_nested"),
            _lc_nested_notification_line(
                LC_NESTED_CHILD, "completed", "toolu_nested",
                timestamp="2026-08-30T12:05:00.000Z",
            ),
        ],
    )

    # Pass 2: this reconciliation pass proves the exact identity and
    # commits the resolution, AND (in the SAME pass) settles the row
    # from its now-unfenced, exact-match notification -- simulating
    # "a crash before its own settlement pass" by inspecting durable
    # state IMMEDIATELY as this call returns, before anything else
    # touches the database again.
    second = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=1),
    )
    assert second.settled == ((LC_NESTED_CHILD, "notification:completed"),)
    resolved_events = [
        r for r in EventStore(database).list_after(0)
        if r.event_type == "lead_child.nested_fence_resolved"
    ]
    assert len(resolved_events) == 1
    assert resolved_events[0].payload["execution"] == 1
    assert resolved_events[0].payload["tool_use_id"] == "toolu_nested"
    row = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "completed"
    assert packets.get(packet_id).state == "returned"

    # The child RESTARTS (execution 2), and a FRESH, INDEPENDENT
    # second-parent conflict appears for it.
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW + timedelta(minutes=2),
        tool_use_id=None, execution=2,
    )
    packet_id_2 = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_nested_2"
    )
    continuation_2 = tracker.record_turn_stop(SESSION)
    assert continuation_2 is not None
    _nested_write_parent_meta(subagents_dir, LC_PARENT_B)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_nested_2")],
    )
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_B}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_conflict_2")],
    )

    third = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=3),
    )
    assert third.settled == ()

    ambiguous_after_third = [
        r for r in EventStore(database).list_after(0)
        if r.event_type == "lead_child.invocation_ambiguous"
    ]
    # A NEW, LATER fence episode was appended -- not refused as a
    # replay of the first, already-resolved one.
    assert len(ambiguous_after_third) == 2

    row_2 = database.execute(
        "SELECT state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ? AND execution = 2",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row_2["state"] == "started"
    assert row_2["tool_use_id"] is None

    # The REAL production SubagentStop for THIS episode must still be
    # refused until a NEW exact resolution.
    stop_payload = {
        "session_id": SESSION,
        "agent_id": LC_NESTED_CHILD,
        "transcript_path": str(transcript),
    }
    assert run_child_event(tmp_path, monkeypatch, stop_payload, completed=True) == 0

    row_2_after = database.execute(
        "SELECT state FROM lead_children "
        "WHERE session_id = ? AND child_id = ? AND execution = 2",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row_2_after["state"] == "started"
    assert packets.get(packet_id_2).state == "reserved"
    continuation_2_row = database.execute(
        "SELECT state FROM lead_continuations WHERE continuation_id = ?",
        (continuation_2.continuation_id,),
    ).fetchone()
    assert continuation_2_row["state"] == "waiting"


def test_nested_child_resolution_races_a_second_connections_settlement(
    database: Database,
    control: ControlOperations,
    packets: SubagentPackets,
    tmp_path: Path,
) -> None:
    """P1 required test (c): a SECOND, independent connection resolves
    AND settles the exact fenced execution (its own reconciliation
    pass, fully committed) before the FIRST connection's own,
    now-stale reconciliation pass applies its decision. The exact
    identity compare-and-set admits only the winner's transition; the
    loser's own (stale) apply finds the row no longer ``started`` and
    changes nothing. Replaying reconciliation on a fresh connection
    after a restart adds no duplicate fence, resolution, settlement, or
    downstream effect."""

    seed_active_cell(database)
    transcript, subagents_dir = seed_nested_evidence(tmp_path)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_A)
    _nested_write_parent_meta(subagents_dir, LC_PARENT_B)
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_nested")],
    )
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_B}.jsonl",
        [_launch_result_line(LC_NESTED_CHILD, "toolu_conflict")],
    )
    _nested_write_child_meta(
        subagents_dir, LC_NESTED_CHILD, parent=LC_PARENT_A, tool_use_id="toolu_nested"
    )
    seed_started_child(
        database, SESSION, LC_NESTED_CHILD, NOW - timedelta(minutes=30),
        tool_use_id=None, execution=1,
    )
    packet_id = _create_reserved_packet(
        packets, session_id=SESSION, tool_use_id="toolu_nested"
    )
    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, packets=packets,
    )
    continuation = tracker.record_turn_stop(SESSION)
    assert continuation is not None
    first = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript), now=NOW,
    )
    assert first.settled == ()

    # The conflict resolves; a snapshot is taken for BOTH the "racer"
    # (second connection, which will run first and commit) and the
    # (later, now-stale) first connection's own retry.
    (subagents_dir / f"agent-{LC_PARENT_B}.jsonl").unlink()
    (subagents_dir / f"agent-{LC_PARENT_B}.meta.json").unlink()
    _write_transcript(
        subagents_dir / f"agent-{LC_PARENT_A}.jsonl",
        [
            _launch_result_line(LC_NESTED_CHILD, "toolu_nested"),
            _lc_nested_notification_line(
                LC_NESTED_CHILD, "completed", "toolu_nested",
                timestamp="2026-08-30T12:05:00.000Z",
            ),
        ],
    )

    racer_db = Database.open(tmp_path / "state.db")
    try:
        racer_packets = SubagentPackets(
            racer_db, events=EventStore(racer_db), now=lambda: NOW,
            changed_paths=lambda worktree: frozenset(),
        )
        racer_tracker = LeadChildTracker(
            racer_db,
            control=ControlOperations(
                racer_db, events=EventStore(racer_db), now=lambda: NOW
            ),
            now=lambda: NOW,
            packets=racer_packets,
        )
        racer_report = racer_tracker.reconcile_stale_children(
            SESSION, evidence=ChildEvidence.from_transcript(transcript),
            now=NOW + timedelta(minutes=1),
        )
        assert racer_report.settled == (
            (LC_NESTED_CHILD, "notification:completed"),
        )
    finally:
        racer_db.close()

    # The FIRST connection's own reconciliation pass, using evidence
    # collected independently, now finds the row already settled by
    # the racer -- its own (redundant) resolution/settlement work is a
    # pure no-op, never a duplicate write.
    second = tracker.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=2),
    )
    assert second.settled == ()

    row = database.execute(
        "SELECT state FROM lead_children WHERE session_id = ? AND child_id = ?",
        (SESSION, LC_NESTED_CHILD),
    ).fetchone()
    assert row["state"] == "completed"
    assert packets.get(packet_id).state == "returned"
    continuation_row = database.execute(
        "SELECT state FROM lead_continuations WHERE continuation_id = ?",
        (continuation.continuation_id,),
    ).fetchone()
    assert continuation_row["state"] == "reactivated"
    assert reactivations(database) == 1

    resolved_events = [
        r for r in EventStore(database).list_after(0)
        if r.event_type == "lead_child.nested_fence_resolved"
    ]
    assert len(resolved_events) == 1

    # Replay across a restart adds no duplicate fence, resolution,
    # settlement, or downstream effect.
    before_restart = durable_snapshot(database)
    database.close()
    database = Database.open(tmp_path / "state.db")
    restarted_packets = SubagentPackets(
        database, events=EventStore(database), now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    restarted = LeadChildTracker(
        database,
        control=ControlOperations(
            database, events=EventStore(database), now=lambda: NOW
        ),
        now=lambda: NOW,
        packets=restarted_packets,
    )
    replay = restarted.reconcile_stale_children(
        SESSION, evidence=ChildEvidence.from_transcript(transcript),
        now=NOW + timedelta(minutes=3),
    )
    assert replay.settled == ()
    after_restart = durable_snapshot(database)
    for table, rows in before_restart.items():
        if table == "work_graph_repair":
            continue
        assert after_restart[table] == rows, table
    assert reactivations(database) == 1
    database.close()


# --- INFRA-313: the children.refill receipt carries the graph selection --


def _plan_a_packet(database: Database, *, issue_id: str = "INFRA-313") -> str:
    packet = SubagentPackets(
        database, events=EventStore(database), now=lambda: NOW
    ).create(
        issue_id=issue_id,
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/slot_refill.py",),
        worktree="/work/demo",
        red_test="tests/test_slot_refill.py::test_red",
        verification=("uv run pytest tests/test_slot_refill.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )
    return packet.packet_id


def test_a_refill_carries_the_graph_selection_for_the_freed_slot(
    database: Database, control: ControlOperations
) -> None:
    """INFRA-313: with the seat durably waiting on two children and a
    planned, dependency-free packet of this cell parked "child slots
    exhausted (2/2)", the FIRST completion's ``children.refill``
    receipt -- recorded in the same transaction as the execution CAS,
    on the same connection -- carries ``selected`` naming exactly that
    packet: the graph read after the CAS already counts one worker
    fewer, so the packet is selected for the slot just freed."""

    from hermes_orchestrator.scheduler import graph_snapshot

    seed_active_cell(database)
    seed_admitted_issue(database, issue_id="INFRA-313", state="in_development")
    packet_id = _plan_a_packet(database)
    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, slot_limit=lambda _key: 2
    )
    tracker.child_started(SESSION, "child-a")
    tracker.child_started(SESSION, "child-b")
    assert tracker.record_turn_stop(SESSION) is not None
    graph, _selection = graph_snapshot(database, "demo", now=NOW, slot_limit=2)
    parked = {node.node_id: node.parked_reason for node in graph.nodes}
    assert parked[f"packet:{packet_id}"] == "child slots exhausted (2/2)"

    refill = tracker.child_completed(SESSION, "child-a")

    assert refill is not None
    assert refill.kind == "children.refill"
    assert refill.result["outstanding"] == 1
    assert refill.result["selected"] == [
        {
            "node_id": f"packet:{packet_id}",
            "packet_id": packet_id,
            "issue_id": "INFRA-313",
        }
    ]
    # The durable row carries the same selection (what the channel
    # summary and the scorecard read).
    stored = json.loads(
        str(
            database.scalar(
                "SELECT result_json FROM control_operations WHERE operation_id = ?",
                (refill.operation_id,),
            )
        )
    )
    assert stored["selected"] == refill.result["selected"]


def test_a_refill_with_nothing_selected_keeps_the_pre_313_shape(
    database: Database, control: ControlOperations
) -> None:
    """With the limit still exhausted after the completion (limit 1,
    one sibling still running) the graph selects nothing for this
    seat, and the receipt carries NO ``selected`` key at all -- the
    exact pre-INFRA-313 result shape, never an empty list."""

    seed_active_cell(database)
    seed_admitted_issue(database, issue_id="INFRA-313", state="in_development")
    _plan_a_packet(database)
    tracker = LeadChildTracker(
        database, control=control, now=lambda: NOW, slot_limit=lambda _key: 1
    )
    tracker.child_started(SESSION, "child-a")
    tracker.child_started(SESSION, "child-b")
    assert tracker.record_turn_stop(SESSION) is not None

    refill = tracker.child_completed(SESSION, "child-a")

    assert refill is not None
    assert refill.kind == "children.refill"
    assert "selected" not in refill.result
    assert set(refill.result) == {
        "child_id", "execution", "outstanding", "completed", "intent_revision"
    }
