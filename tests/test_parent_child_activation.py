"""INFRA-349 urgent regression (Linear, 2026-09-15 16:55 UTC): a planned
child packet must never pre-empt its own parent's activation.

On runtime 02ffd972 ``graph_snapshot(..., activating_issue='1ALL-3046', slot_limit=6)``
selected the issue's own planned packet ``0ec224d5`` first (packets sort
before issues), then skipped the bound alias ``roadmap:pr2:1all-3046``
for a "claim conflict with selected packet:0ec224d5..." on the seven
files both share, so ``selected_issue_ids`` was empty and
``cells._activate_issue_body`` refused the same published assignment's
ACK forever.

Two composed rules fix this through the existing graph/selection
operations, never a second scheduler:

1. a child packet cannot launch outside its parent's ACTIVE execution --
   a planned packet whose parent issue is not ``in_development`` is
   parked (``waiting for parent issue ... activation``), never eligible,
   so it is not even a candidate while the parent is still queued,
   activating, or in review;
2. a child's claims never conflict with its own parent -- neither in
   ``build_graph``'s claim check for a bound alias against a
   claim-holding packet of the same issue, nor in ``select_dispatch``'s
   per-round ``claim_owner`` bookkeeping.

Unrelated conflicts (a packet of a DIFFERENT issue) are preserved
exactly as before (see
``test_scheduler.test_unified_claim_vocabulary_resolves_packet_vs_bound_roadmap_overlap``
and the cross-issue case below).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.cells import _graph_selected_issue
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import bind_node
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    build_graph,
    issue_node_id,
    packet_node_id,
)
from hermes_orchestrator.scheduler import graph_snapshot, selected_issue_ids
from tests.test_project_work_graph import PROJECT, seed_issue, seed_lease, seed_packet

NOW = datetime(2026, 9, 15, 16, 55, tzinfo=UTC)
ISSUE = "1ALL-3046"
ALIAS = "roadmap:pr2:1all-3046"
PACKET = "0ec224d5903747578b56ca1b8ba16da3"
SEVEN_FILES = [f"src/fee/{name}.ts" for name in ("a", "b", "c", "d", "e", "f", "g")]


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _seed_parent_with_planned_child(
    database: Database, *, issue_state: str, with_lease: bool = True
) -> None:
    seed_issue(database, ISSUE, state=issue_state)
    if with_lease:
        # Targeting/idle dispatch register the lease before the commit
        # that activates the issue -- exactly the production shape.
        seed_lease(database, ISSUE)
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id=ALIAS,
        project_key=PROJECT,
        title="fee totals",
        issue_id=ISSUE,
        claims=tuple(f"file:{path}" for path in SEVEN_FILES),
    )
    bind_node(
        database,
        node_id=ALIAS,
        execution_node=issue_node_id(ISSUE),
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )
    seed_packet(
        database,
        PACKET,
        issue_id=ISSUE,
        state="planned",
        allowed_files=SEVEN_FILES,
        worktree="/repo/lane",
    )


def test_activation_selects_the_parent_despite_its_own_planned_child(
    database: Database,
) -> None:
    _seed_parent_with_planned_child(database, issue_state="queued")

    graph, selection = graph_snapshot(
        database, PROJECT, now=NOW, activating_issue=ISSUE
    , slot_limit=6)

    # The exact production predicate: the parent is graph-selected.
    assert ISSUE in selected_issue_ids(graph, selection)
    assert ALIAS in selection.selected
    # The child is not a candidate at all while its parent is inactive.
    packet_node = packet_node_id(PACKET)
    assert packet_node not in graph.eligible
    assert packet_node not in selection.selected
    child = next(node for node in graph.nodes if node.node_id == packet_node)
    assert child.dispatch_eligible is False
    assert child.parked_reason is not None
    assert "parent issue 1ALL-3046" in child.parked_reason
    # Nothing was skipped for a parent/child claim conflict.
    assert not any("claim conflict" in reason for reason in selection.skipped.values())

    # The composed ACK predicate cells._activate_issue_body consults.
    selected, reason = _graph_selected_issue(
        database, project_key=PROJECT, issue_id=ISSUE, now=NOW
    , slot_limit=6)
    assert (selected, reason) == (True, None)


def test_child_is_reservable_only_once_the_parent_is_active(
    database: Database,
) -> None:
    _seed_parent_with_planned_child(database, issue_state="in_development")

    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

    packet_node = packet_node_id(PACKET)
    child = next(node for node in graph.nodes if node.node_id == packet_node)
    # Normal child reservation: the seven-file overlap with the parent's
    # own bound alias is the intended parent/child pattern, never a
    # conflict -- the packet is dispatch-eligible for the admission
    # gate's ``guard`` (packet_admission) exactly as before.
    assert child.dispatch_eligible is True, child.parked_reason
    assert packet_node in graph.eligible
    # The parent (running) still holds its claims against everyone else.
    parent = next(node for node in graph.nodes if node.node_id == ALIAS)
    assert parent.dispatch_eligible is False


@pytest.mark.parametrize("issue_state", ["queued", "review"])
def test_child_never_launches_outside_its_parents_active_execution(
    database: Database, issue_state: str
) -> None:
    """Also the D2 fixture: a correction packet must not look
    dispatchable while its parent's candidate is in Merger custody."""

    _seed_parent_with_planned_child(
        database, issue_state=issue_state, with_lease=False
    )

    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

    child = next(
        node for node in graph.nodes if node.node_id == packet_node_id(PACKET)
    )
    assert child.dispatch_eligible is False
    assert child.parked_reason is not None
    assert child.parked_reason.startswith(
        "waiting for parent issue 1ALL-3046 activation"
    ), child.parked_reason
    assert f"(currently {issue_state})" in child.parked_reason


def test_unrelated_cross_issue_conflict_is_preserved(database: Database) -> None:
    """A reserved packet of a DIFFERENT running issue sharing a file with
    the activating parent's alias still parks the alias, exactly as
    before: only the parent/child pairing is exempt."""

    _seed_parent_with_planned_child(database, issue_state="queued")
    seed_issue(database, "OTHER-1", state="in_development")
    seed_packet(
        database,
        "other-reserved",
        issue_id="OTHER-1",
        state="reserved",
        allowed_files=[SEVEN_FILES[0]],
        worktree="/repo/other-lane",
    )

    graph, selection = graph_snapshot(
        database, PROJECT, now=NOW, activating_issue=ISSUE
    , slot_limit=6)

    assert ISSUE not in selected_issue_ids(graph, selection)
    alias = next(node for node in graph.nodes if node.node_id == ALIAS)
    assert alias.parked_reason is not None
    assert "other-re" in alias.parked_reason
    assert SEVEN_FILES[0] in alias.parked_reason
