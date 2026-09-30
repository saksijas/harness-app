"""INFRA-340 item 3(c): restart/replay recovery at the completion boundary.

Two independent proofs, each closing and reopening the on-disk
``Database`` between the interrupted phase and its recovery:

1. A verification receipt is genuinely recorded (a real, signed
   ``Verifier.run_verified`` receipt -- never a hand-forged row), but
   the node it belongs to is bound to that evidence only AFTER the
   receipt exists, so ``run_verified``'s own same-transaction
   ``graph_lifecycle.reconcile_in`` call never sees the binding and
   never completes it -- exactly the shape
   ``tests/test_graph_verification_evidence.py``'s own
   ``test_restart_tick_selects_the_same_evidence_and_writes_nothing_twice``
   uses to prove only a repair ``tick`` can pick it up. Here the
   predecessor node gates a real successor issue's graph dispatch
   eligibility (an ``admit_bound_in`` roadmap alias, exactly like
   ``tests/test_queue_add_bound.py``'s own prerequisite shape), so
   "the successor wake is emitted once" is the concrete,
   production-meaningful signal this codebase actually uses for it:
   the successor issue enters ``scheduler.selected_issue_ids`` exactly
   once a restart's ``tick`` completes the predecessor, and a further
   restart-and-tick changes nothing.
2. A ``review_merged`` completion policy whose review is durably
   ``merged`` (the review row transitions and its ``review.merged``
   event commits -- the merge itself is genuinely proven), but no
   ``tick`` ever ran afterward to observe it -- exactly the shape
   ``tests/test_graph_verification_evidence.py``'s own
   ``test_review_merged_and_verification_receipt_are_independent``
   uses (a plain ``UPDATE`` + event append, with no reconciliation
   call in the same transaction). A restart's ``tick`` completes the
   bound node exactly once and releases the very same kind of real
   successor issue exactly once.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.graph_lifecycle import admit_bound_in, bind_node, tick
from hermes_orchestrator.project_work_graph import WorkGraphStore, build_graph
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.scheduler import select_dispatch, selected_issue_ids
from hermes_orchestrator.verifier import Verifier
from tests.test_project_work_graph import seed_issue
from tests.test_verifier import build_repo

PROJECT = "demo"
NOW = datetime(2026, 9, 15, 3, 0, tzinfo=UTC)
PASS_COMMAND = "python3 -c \"print('1 passed')\""


@pytest.fixture
def database(tmp_path: Path) -> Any:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return build_repo(tmp_path)


def _reopen(path: Path) -> Database:
    return Database.open(path)


def _db_path(database: Database) -> Path:
    return Path(database.execute("PRAGMA database_list").fetchone()[2])


def _state(database: Database, node_id: str) -> str:
    return str(
        database.execute(
            "SELECT state FROM work_nodes WHERE node_id=?", (node_id,)
        ).fetchone()[0]
    )


def _reconciled_events(database: Database) -> list[dict[str, Any]]:
    return [
        json.loads(row["payload_json"])
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type='work_graph.reconciled' "
            "ORDER BY sequence"
        ).fetchall()
    ]


def _admit_successor_issue(database: Database, *, issue_id: str, node_id: str) -> None:
    """A real successor issue whose own graph node -- ``node_id``, an
    ``admit_bound_in`` roadmap alias exactly like
    ``tests/test_queue_add_bound.py``'s ``roadmap:m4`` -- is what a
    predecessor edge parks or releases. Not yet linked to any
    predecessor; the caller adds that edge separately.
    """

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id=node_id, project_key=PROJECT, title=f"Successor for {issue_id}"
    )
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
                issue_id=issue_id,
                project_key=PROJECT,
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"admit-{issue_id}",
            ),
            node_id=node_id,
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
    assert issue.issue_id == issue_id


def _successor_selected(database: Database, issue_id: str) -> bool:
    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    return issue_id in selected_issue_ids(graph, select_dispatch(graph))


# ---------------------------------------------------------------------------
# 1. Verification receipt: tick lost before the successor signal.
# ---------------------------------------------------------------------------


def test_verification_completion_interrupted_before_successor_recovers_once(
    database: Database,
    repo: Path,
    tmp_path: Path,
) -> None:
    successor_issue = "OLD-6001"
    successor_node = "roadmap:completion-successor"
    predecessor_node = "roadmap:completion-predecessor"
    state_dir = tmp_path / "state"
    verifier = Verifier(
        database, events=EventStore(database), state_dir=state_dir, now=lambda: NOW
    )

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id=predecessor_node, project_key=PROJECT, title="Predecessor gate"
    )
    _admit_successor_issue(database, issue_id=successor_issue, node_id=successor_node)
    store.upsert_edge(
        from_node=predecessor_node, to_node=successor_node, project_key=PROJECT
    )

    # The successor is durably parked on the predecessor before any
    # evidence exists at all.
    assert _successor_selected(database, successor_issue) is False

    # --- Phase 1: the receipt is genuinely recorded, but BEFORE the ----
    # --- predecessor node is bound to it -- ``run_verified``'s own -----
    # --- same-transaction ``reconcile_in`` call sees no binding to -----
    # --- complete, so nothing here observes or releases the successor --
    gate_id = "gate-completion-recovery"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    receipt = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    bind_node(
        database,
        node_id=predecessor_node,
        execution_node=f"verification:{gate_id}",
        completion={"kind": "verification_receipt", **context},
        expected_revision=0,
        now=NOW,
    )
    assert _state(database, predecessor_node) == "planned"
    assert _successor_selected(database, successor_issue) is False
    assert _reconciled_events(database) == []

    path = _db_path(database)
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    # --- Phase 2: restart, then the existing repair tick completes the -
    # --- predecessor and releases the successor exactly once -----------
    database.close()
    reopened = _reopen(path)
    try:
        result = tick(reopened, now=NOW, state_dir=state_dir)
        assert len(result) == 1
        assert _state(reopened, predecessor_node) == "done"
        reconciled = _reconciled_events(reopened)
        assert len(reconciled) == 1
        assert reconciled[0]["evidence"]["receipt_id"] == receipt.receipt_id
        assert _successor_selected(reopened, successor_issue) is True
        events_after_first_tick = reopened.execute(
            "SELECT COUNT(*) FROM events"
        ).fetchone()[0]
        assert events_after_first_tick > events_before
    finally:
        reopened.close()

    # --- Phase 3: a second restart and a second tick change nothing ----
    second_reopen = _reopen(path)
    try:
        again = tick(second_reopen, now=NOW + timedelta(minutes=5), state_dir=state_dir)
        assert again == []
        assert len(_reconciled_events(second_reopen)) == 1
        assert (
            second_reopen.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            == events_after_first_tick
        )
        assert _successor_selected(second_reopen, successor_issue) is True
    finally:
        second_reopen.close()


# ---------------------------------------------------------------------------
# 2. review_merged: the binding tick lost after a proven merge.
# ---------------------------------------------------------------------------


def test_review_merged_completion_interrupted_before_binding_tick_recovers_once(
    database: Database,
) -> None:
    reviewed_issue = "OLD-7001"
    reviewed_node = f"roadmap:reviewed-{reviewed_issue.lower()}"
    successor_issue = "OLD-7002"
    successor_node = "roadmap:review-completion-successor"

    seed_issue(database, reviewed_issue, state="review")
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id=reviewed_node,
        project_key=PROJECT,
        title="Reviewed slice",
        issue_id=reviewed_issue,
    )
    _admit_successor_issue(database, issue_id=successor_issue, node_id=successor_node)
    store.upsert_edge(
        from_node=reviewed_node, to_node=successor_node, project_key=PROJECT
    )

    database.execute(
        "INSERT INTO reviews (review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, created_at, "
        "updated_at) VALUES ('review-7001', ?, ?, 'wake-7001', 'repo', "
        "'branch', 1, 'sha-7001', 'approved', ?, ?)",
        (PROJECT, reviewed_issue, NOW.isoformat(), NOW.isoformat()),
    )
    bind_node(
        database,
        node_id=reviewed_node,
        execution_node=f"issue:{reviewed_issue}",
        completion={
            "kind": "review_merged",
            "review_id": "review-7001",
            "reviewed_sha": "sha-7001",
        },
        expected_revision=0,
        now=NOW,
    )
    assert _successor_selected(database, successor_issue) is False

    # --- Phase 1: the merge is genuinely proven (the review row --------
    # --- transitions and its event commits), but no tick ever runs -----
    # --- afterward -- the binding's own watermark check is never -------
    # --- triggered in this process life ---------------------------------
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state='merged', merge_sha='merge-7001' "
            "WHERE review_id='review-7001'"
        )
        EventStore(connection).append(
            connection,
            EventInput(
                event_type="review.merged",
                aggregate_type="review",
                aggregate_id="review-7001",
                payload={},
            ),
        )
    assert _state(database, reviewed_node) == "planned"
    assert _successor_selected(database, successor_issue) is False
    assert _reconciled_events(database) == []

    path = _db_path(database)
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    # --- Phase 2: restart; the existing repair tick observes the -------
    # --- proven merge, completes the node, and releases the successor --
    # --- exactly once -----------------------------------------------------
    database.close()
    reopened = _reopen(path)
    try:
        result = tick(reopened, now=NOW)
        assert len(result) == 1
        assert _state(reopened, reviewed_node) == "done"
        reconciled = _reconciled_events(reopened)
        assert len(reconciled) == 1
        assert reconciled[0]["evidence"]["review_id"] == "review-7001"
        assert _successor_selected(reopened, successor_issue) is True
        events_after_first_tick = reopened.execute(
            "SELECT COUNT(*) FROM events"
        ).fetchone()[0]
        assert events_after_first_tick > events_before
    finally:
        reopened.close()

    # --- Phase 3: a second restart and a second tick change nothing ----
    second_reopen = _reopen(path)
    try:
        again = tick(second_reopen, now=NOW + timedelta(minutes=5))
        assert again == []
        assert len(_reconciled_events(second_reopen)) == 1
        assert (
            second_reopen.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            == events_after_first_tick
        )
        assert _successor_selected(second_reopen, successor_issue) is True
    finally:
        second_reopen.close()
