"""INFRA-340 item 3(a): restart/replay recovery at the admission boundary.

``graph_lifecycle.admit_bound_in`` admits an issue AND binds its roadmap
node atomically (INFRA-336). In production, a dispatch owner then
publishes the seat's ``lead_assignments`` row in the SAME transaction as
the issue's activation and (outside that transaction) notifies the seat's
live channel of the new work. This module proves the case where the
durable admission and assignment commit but the notification never
reaches the seat -- a crash, a dropped outbox publish, a channel that
never registered in time -- by never performing that notification at
all, reopening the ``Database`` to simulate the daemon restarting with no
memory of the crash, and then running the existing, real recovery path:
:class:`~hermes_orchestrator.lead_intake.LeadIntakePoll`, the lead's own
fallback drain over durable rows (``lead_terminal_wakes``,
``lead_corrections``, ``lead_assignments``, ``control_operations``) that
does not depend on any live channel notification having arrived. Its
claim (:meth:`LeadIntakePoll._acquire`) itself runs
``intent_revision.admit_continuation`` on the same connection, so this
single production entry point exercises two of the three recovery paths
item 3 names.

Every phase closes and reopens the ``Database`` against the same on-disk
file (never the shared in-process handle) so nothing in this proof
depends on any Python object surviving the simulated restart, and every
phase asserts row counts on the exact tables the recovery touches.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import admit_bound_in
from hermes_orchestrator.issue_targeting import compose_issue_target
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.lead_intake import (
    ASSIGNMENT_READY,
    IntakeNoOffer,
    IntakeOffer,
    LeadIntakePoll,
)
from hermes_orchestrator.project_work_graph import WorkGraphStore, build_graph
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.scheduler import select_dispatch, selected_issue_ids
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.test_lead_intake import _FakeGit, seed_channel_registration

PROJECT = "demo"
ISSUE = "OLD-4001"
CELL = "cell-recovery"
SESSION = "55555555-5555-4555-8555-555555555555"
NOW = datetime(2026, 9, 15, 3, 0, tzinfo=UTC)

_TABLES = (
    "admitted_issues",
    "work_nodes",
    "work_node_bindings",
    "lead_assignments",
    "lead_intake_deliveries",
    "events",
)


def _dump(database: Database) -> dict[str, list[tuple[Any, ...]]]:
    return {
        table: [
            tuple(row)
            for row in database.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        ]
        for table in _TABLES
    }


def _seed_cell(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, 'active', 'max-a', ?, ?, ?)",
            (CELL, PROJECT, SESSION, NOW.isoformat(), NOW.isoformat()),
        )
    seed_channel_registration(database, session_id=SESSION, cell_id=CELL)


def _seed_roadmap_node(database: Database) -> None:
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:recovery-target",
        project_key=PROJECT,
        title="Recovery target",
        deliverable="M-recovery",
    )


_PACKAGE_HASH = (
    "9f6f0c47f4a0e9dcbb2e6cdb0e9c5eeb5e4b2a8f0f3f7a9c1c9d0a4c9f0e6b71"
)


def _seed_composable_prerequisites(database: Database) -> None:
    """Everything ``compose_issue_target`` needs beyond the admitted
    issue and active cell (INFRA-294): a live development-lane profile
    lease, an active worker binding at generation 1, and that
    generation's bound package snapshot. Mirrors
    ``tests.test_lead_intake.seed_fallback_composable_target`` (same
    shape, this module's own cell/session)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, lane_role, acquired_at) "
            "VALUES ('max-a', ?, 'active', 'development', ?)",
            (PROJECT, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES ('binding-recovery', ?, 1, ?, "
            "'max-a', 'active', ?)",
            (CELL, SESSION, NOW.isoformat()),
        )
        connection.execute(
            "INSERT OR IGNORE INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at) "
            "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
            (_PACKAGE_HASH, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES "
            "(?, 1, ?, ?)",
            (CELL, _PACKAGE_HASH, NOW.isoformat()),
        )


def _admit_and_dispatch(database: Database, *, repo: Path) -> str:
    """The durable half of admission+dispatch: commit ``admit_bound_in``
    and compose the seat's real target (claim, worktree lease, and
    immutable package-bearing assignment, all in one transaction --
    the same ``compose_issue_target`` production dispatch uses).
    Deliberately never notifies any channel or wakes anything else --
    this is "the wake/channel notification is lost", not merely
    delayed.
    """

    queue = QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={PROJECT},
        now=lambda: NOW,
    )
    with database.transaction() as connection:
        issue, _binding = admit_bound_in(
            connection,
            queue=queue,
            request=AdmissionRequest(
                issue_id=ISSUE,
                project_key=PROJECT,
                linear_priority=1,
                admitted_by="operator",
                instruction_id="recovery-admit",
            ),
            node_id="roadmap:recovery-target",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
    assert issue.issue_id == ISSUE

    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    assert ISSUE in selected_issue_ids(graph, select_dispatch(graph))

    _seed_composable_prerequisites(database)

    events = EventStore(database)
    assignments = LeadAssignments(database, events=events, now=lambda: NOW)
    leases = WorktreeLeases(database, events, now=lambda: NOW)
    composed = compose_issue_target(
        database,
        events=events,
        assignments=assignments,
        leases=leases,
        git=_FakeGit(),
        issue_id=ISSUE,
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        instruction="recover this after the lost notification",
        known_projects={PROJECT},
        repo_path=repo,
        slot_limit=6,
    )
    return composed.assignment.assignment_id


def test_lost_notification_is_recovered_exactly_once_after_restart(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.db"
    repo = tmp_path / "repo"
    repo.mkdir()

    # --- Phase 1: admission + dispatch commit; notification is lost -----
    database = Database.open(path)
    try:
        _seed_cell(database)
        _seed_roadmap_node(database)
        assignment_id = _admit_and_dispatch(database, repo=repo)
        before_restart = _dump(database)
        assert len(before_restart["admitted_issues"]) == 1
        assert len(before_restart["lead_assignments"]) == 1
        # No lead_intake_deliveries row exists yet: nothing has offered
        # or delivered this assignment to the seat -- the notification
        # genuinely never happened, not merely a lost acknowledgement of
        # one that did.
        assert before_restart["lead_intake_deliveries"] == []
    finally:
        database.close()

    # --- Phase 2: restart (fresh Database over the same file); recover --
    reopened = Database.open(path)
    try:
        after_restart = _dump(reopened)
        assert after_restart == before_restart

        poll = LeadIntakePoll(database=reopened)
        offer = poll.next_offer(SESSION)

        assert isinstance(offer, IntakeOffer), offer
        assert offer.kind == ASSIGNMENT_READY
        assert offer.packet_id == assignment_id

        acknowledged = poll.acknowledge(
            session_id=SESSION,
            packet_id=assignment_id,
            offer_token=offer.offer_token,
        )
        assert acknowledged is True

        delivered = _dump(reopened)
        assert len(delivered["lead_assignments"]) == 1
        assert len(delivered["lead_intake_deliveries"]) == 1
        delivery_row = reopened.execute(
            "SELECT state FROM lead_intake_deliveries WHERE packet_id = ?",
            (assignment_id,),
        ).fetchone()
        assert delivery_row["state"] == "delivered"
    finally:
        reopened.close()

    # --- Phase 3: a second restart and a second recovery pass must not --
    # --- offer, deliver, or duplicate anything -----------------------------
    second_reopen = Database.open(path)
    try:
        poll = LeadIntakePoll(database=second_reopen)
        second_offer = poll.next_offer(SESSION)
        assert second_offer is None or isinstance(second_offer, IntakeNoOffer)

        final = _dump(second_reopen)
        assert len(final["lead_assignments"]) == 1
        assert len(final["lead_intake_deliveries"]) == 1
        assert final["lead_intake_deliveries"] == delivered["lead_intake_deliveries"]
    finally:
        second_reopen.close()
