"""Composed completion -> successor-readiness regression (INFRA-349).

Production acceptance fixture (2026-09-15 16:25 UTC): a supported
completion disposition (``a4993fc1db4948ecabe3f8a0ab479518``) settled
admitted issue INFRA-280 to done after a verified PR/runtime evidence
pair -- an ``obsolete`` waiver over a blocking residual (a stale
review/claim row) unrelated to the roadmap node itself. Its bound
roadmap node (``roadmap:ao-280``, a plain ``manual``-policy binding)
nevertheless stayed ``planned``: nothing wired the issue's own Done
write to that node's completion at all, so ``roadmap:ao-349`` (bound to
a successor issue and waiting on ``roadmap:ao-280`` through a
prerequisite edge) stayed parked despite the issue path already
considering INFRA-280 finished. The coordinator's only way out was a
manual ``work-graph set-state`` on the bound node. That is the
duplicate completion ownership this module's regression proves closed:
EVERY durable "admitted issue reaches done" writer now completes its
bound roadmap node in the SAME transaction, through the ONE shared
``graph_lifecycle.complete_bound_node_in`` helper, so a successor
becomes selectable with no second manual alias-completion command.

(Separately, INFRA-349 also narrowed ``residual_completion.
_observe_work_nodes`` itself: a bound roadmap node whose OWN completion
policy will settle automatically the instant its issue reaches done --
``manual`` always, ``review_merged`` once its named review is proven
merged -- is no longer reported as a blocking residual at all, since no
operator decision is needed for it any more. See
``tests/test_residual_completion.py``.)

Every test here drives REAL collaborators (``Database.open``,
``QueueService``, ``WorkGraphStore``, ``graph_lifecycle``, and for the
post-merge path the full ``ReviewService`` acceptance harness) end to
end -- nothing is mocked at the seam this regression is about.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator import graph_lifecycle
from hermes_orchestrator.completion_barrier import CompletionBarrier
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import bind_node, tick
from hermes_orchestrator.project_work_graph import WorkGraphStore, build_graph
from hermes_orchestrator.queue import QueueService, ScopeRequired
from hermes_orchestrator.residual_completion import ResidualDecision
from hermes_orchestrator.residual_dispositions import ResidualDispositionStore
from hermes_orchestrator.scheduler import select_dispatch, selected_issue_ids
from tests.integration.test_codex_merge_acceptance import (
    GOOD,
    Acceptance,
)
from tests.integration.test_codex_merge_acceptance import (
    NOW as MERGE_NOW,
)

PROJECT = "demo"
#: The fixture's own timestamp -- every non-harness test below shares it.
NOW = datetime(2026, 9, 15, 16, 25, 0, tzinfo=UTC)

ISSUE_X = "INFRA-280"
NODE_A = "roadmap:ao-280"
ISSUE_Y = "INFRA-349"
NODE_B = "roadmap:ao-349"


@pytest.fixture
def database(tmp_path: Path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _admission(issue_id: str, *, chat: str) -> AdmissionRequest:
    return AdmissionRequest(
        issue_id=issue_id,
        project_key=PROJECT,
        linear_priority=1,
        admitted_by="operator",
        instruction_id=chat,
    )


def _seed_predecessor_successor_chain(
    database: Database,
    queue: QueueService,
    *,
    node_a_policy: dict | None = None,
) -> WorkGraphStore:
    """Bind ``NODE_A`` to ``ISSUE_X``, ``NODE_B`` to ``ISSUE_Y``, with a
    prerequisite edge ``NODE_A -> NODE_B`` -- the exact shape of the
    production fixture's ``roadmap:ao-280 -> roadmap:ao-349`` chain.
    """

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    queue.admit(_admission(ISSUE_X, chat=f"chat-{ISSUE_X}"))
    queue.admit(_admission(ISSUE_Y, chat=f"chat-{ISSUE_Y}"))
    store.upsert_node(
        node_id=NODE_A, project_key=PROJECT, title="Predecessor", issue_id=ISSUE_X
    )
    store.upsert_node(
        node_id=NODE_B, project_key=PROJECT, title="Successor", issue_id=ISSUE_Y
    )
    store.upsert_edge(from_node=NODE_A, to_node=NODE_B, project_key=PROJECT)
    bind_node(
        database,
        node_id=NODE_A,
        execution_node=f"issue:{ISSUE_X}",
        completion=node_a_policy or {"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )
    bind_node(
        database,
        node_id=NODE_B,
        execution_node=f"issue:{ISSUE_Y}",
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )
    return store


def _node_state(database: Database, node_id: str) -> str:
    row = database.execute(
        "SELECT state FROM work_nodes WHERE node_id=?", (node_id,)
    ).fetchone()
    assert row is not None, node_id
    return str(row["state"])


def _successor_selected(database: Database) -> bool:
    graph = build_graph(database, PROJECT, now=NOW)
    selection = select_dispatch(graph)
    return ISSUE_Y in selected_issue_ids(graph, selection)


# --- path 1: QueueService.complete (operator / residual-disposition target) --


def test_queue_complete_settles_predecessor_and_frees_successor(
    database: Database,
) -> None:
    """``QueueService.complete`` closes ``ISSUE_X`` and, in the SAME
    transaction, completes its bound ``NODE_A`` -- no ``set-state``
    call anywhere in this test -- so ``ISSUE_Y`` becomes selectable
    immediately, no ``tick``/repair pass needed."""

    queue = QueueService(database, EventStore(database), {PROJECT}, now=lambda: NOW)
    _seed_predecessor_successor_chain(database, queue)

    assert not _successor_selected(database)

    queue.complete(ISSUE_X, reason="external delivery", evidence="PR274/runtime76")

    assert _node_state(database, NODE_A) == "done"
    assert _successor_selected(database)
    node_state_event = database.execute(
        "SELECT payload_json FROM events WHERE event_type='work_graph.node_state' "
        "AND aggregate_id=? ORDER BY sequence DESC LIMIT 1",
        (NODE_A,),
    ).fetchone()
    assert node_state_event is not None
    assert "PR274/runtime76" in node_state_event["payload_json"]

    # Replaying the completion is a no-op: the issue's own Done write is
    # already a no-op on replay, and so, transitively, is the bound
    # node's -- no duplicate ``work_graph.node_state`` event.
    events_before = database.scalar(
        "SELECT count(*) FROM events WHERE event_type='work_graph.node_state'"
    )
    queue.complete(ISSUE_X, reason="external delivery", evidence="PR274/runtime76")
    events_after = database.scalar(
        "SELECT count(*) FROM events WHERE event_type='work_graph.node_state'"
    )
    assert events_after == events_before
    assert _node_state(database, NODE_A) == "done"


def test_node_write_failure_leaves_the_issue_not_done(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fault in the bound-node write is a fault in the SAME
    transaction as the issue's own Done write -- by construction there
    is no window where the issue is durably done and the node write has
    not yet run: injecting a failure there rolls back the issue's own
    write too."""

    queue = QueueService(database, EventStore(database), {PROJECT}, now=lambda: NOW)
    _seed_predecessor_successor_chain(database, queue)

    def _boom(*args, **kwargs):
        raise RuntimeError("injected node-write failure")

    monkeypatch.setattr(graph_lifecycle, "complete_bound_node_in", _boom)

    with pytest.raises(RuntimeError, match="injected node-write failure"):
        queue.complete(ISSUE_X, reason="external delivery", evidence="PR274/runtime76")

    assert queue.get(ISSUE_X).state is not IssueState.DONE
    assert _node_state(database, NODE_A) == "planned"
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type='issue.completed'"
        )
        == 0
    )


# --- path 2: the post-merge Done transition (ReviewService harness) --------


@pytest.fixture
def acceptance(tmp_path: Path):
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def test_post_merge_done_transition_settles_predecessor_and_frees_successor(
    acceptance: Acceptance,
) -> None:
    """``ReviewService``'s post-merge Done CAS runs through
    ``QueueService._apply_transition`` (``transition_if_in``) -- the
    SAME shared write path ``QueueService.complete`` funnels through
    for its own Done branch -- so the bound node completes here too,
    with no separate hook needed in ``reviews.py`` itself."""

    database = acceptance.database
    queue = acceptance.queue
    store = WorkGraphStore(database, events=acceptance.events, now=lambda: MERGE_NOW)

    queue.admit(_admission(ISSUE_X, chat=f"chat-{ISSUE_X}"))
    queue.admit(_admission(ISSUE_Y, chat=f"chat-{ISSUE_Y}"))
    store.upsert_node(
        node_id=NODE_A, project_key=PROJECT, title="Predecessor", issue_id=ISSUE_X
    )
    store.upsert_node(
        node_id=NODE_B, project_key=PROJECT, title="Successor", issue_id=ISSUE_Y
    )
    store.upsert_edge(from_node=NODE_A, to_node=NODE_B, project_key=PROJECT)
    bind_node(
        database,
        node_id=NODE_A,
        execution_node=f"issue:{ISSUE_X}",
        completion={"kind": "manual"},
        expected_revision=0,
        now=MERGE_NOW,
    )
    bind_node(
        database,
        node_id=NODE_B,
        execution_node=f"issue:{ISSUE_Y}",
        completion={"kind": "manual"},
        expected_revision=0,
        now=MERGE_NOW,
    )

    assert not _successor_selected(database)

    outcome = await_submit(acceptance, ISSUE_X)
    assert outcome.state == "merged"
    assert queue.get(ISSUE_X).state is IssueState.DONE

    assert _node_state(database, NODE_A) == "done"
    assert _successor_selected(database)


def await_submit(acceptance: Acceptance, issue_id: str):
    """Drive ``Acceptance.submit`` from a sync test function.

    ``Acceptance.submit`` is an ``async def`` (the real merge flow is
    async end to end); every collaborator it drives is otherwise
    synchronous durable-write code, so running it to completion on a
    fresh event loop is exactly what ``pytest.mark.asyncio`` would do
    for an ``async def`` test, without requiring this whole module (and
    its synchronous fixtures) to be async.
    """

    import asyncio

    return asyncio.run(acceptance.submit(issue_id, sha=GOOD))


# --- path 3: a residual completion disposition (the fixture's own path) ----


def test_residual_completion_disposition_settles_predecessor_and_frees_successor(
    database: Database,
) -> None:
    """The fixture's own disposition waived a blocking residual
    UNRELATED to the roadmap node itself (``NODE_A`` is a plain
    ``manual``-policy binding, never itself a blocking ``work_node``
    residual -- see ``tests/test_residual_completion.py``); here that
    residual is a stale active work claim. An ``obsolete`` disposition
    (mirroring the fixture's own supported disposition) resolves it;
    the subsequent ``queue.complete`` is what durably settles the issue
    -- and, in that SAME transaction, completes ``NODE_A`` too (through
    ``graph_lifecycle.complete_bound_node_in``, never the disposition
    itself), so ``ISSUE_Y`` is selectable with no ``work-graph
    set-state`` call."""

    events = EventStore(database)
    queue = QueueService(database, events, {PROJECT}, now=lambda: NOW)
    store = _seed_predecessor_successor_chain(database, queue)
    dispositions = ResidualDispositionStore(
        database, events=events, queue=queue, work_graph=store, now=lambda: NOW
    )
    barrier = CompletionBarrier(database, events=events, dispositions=dispositions)
    queue.residual_check = lambda connection, project_key, issue_id: barrier.check_in(
        connection, project_key=project_key, issue_id=issue_id
    )

    # A stale active work claim -- unrelated to ``NODE_A`` -- is the
    # blocking residual here: completion is refused before any
    # disposition resolves it.
    database.execute(
        "INSERT INTO work_claims("
        "claim_id, project_key, issue_id, cell_id, role, child_lane, "
        "state, opened_at, updated_at) VALUES "
        "('claim-280', ?, ?, 'cell-280', 'development', '', 'active', ?, ?)",
        (PROJECT, ISSUE_X, NOW.isoformat(), NOW.isoformat()),
    )
    with pytest.raises(ScopeRequired):
        queue.complete(ISSUE_X, reason="disposed", evidence="disposition pending")
    assert _node_state(database, NODE_A) == "planned"

    decision = ResidualDecision(
        kind="obsolete",
        decided_by="operator-1",
        evidence={"predicate": "verified PR274/runtime76"},
    )
    with database.transaction() as connection:
        outcome = barrier.dispose_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE_X,
            decision=decision,
            idempotency_key="a4993fc1db4948ecabe3f8a0ab479518",
            reason="verified PR274/runtime76",
        )
    assert outcome.record.disposition == "obsolete"
    # The disposition alone never touches the roadmap node.
    assert _node_state(database, NODE_A) == "planned"
    assert not _successor_selected(database)

    queue.complete(
        ISSUE_X,
        reason="residual disposition obsolete",
        evidence=outcome.record.disposition_id,
    )

    assert queue.get(ISSUE_X).state is IssueState.DONE
    assert _node_state(database, NODE_A) == "done"
    assert _successor_selected(database)

    node_state_event = database.execute(
        "SELECT payload_json FROM events WHERE event_type='work_graph.node_state' "
        "AND aggregate_id=? ORDER BY sequence DESC LIMIT 1",
        (NODE_A,),
    ).fetchone()
    assert node_state_event is not None
    assert outcome.record.disposition_id in node_state_event["payload_json"]


# --- restart + tick: no duplicate successor-readiness signal ---------------


def test_restart_then_tick_never_re_signals_an_already_completed_node(
    database: Database,
) -> None:
    """A ``review_merged``-bound node is the one case ``tick`` could, in
    principle, complete on its own from independent evidence -- proving
    it finds NOTHING new after a restart shows the shared completion
    path really did settle the node in the issue's own transaction,
    never leaving it for the separate, eventually-consistent repair
    sweep to also (redundantly) signal."""

    events = EventStore(database)
    queue = QueueService(database, events, {PROJECT}, now=lambda: NOW)
    store = WorkGraphStore(database, events=events, now=lambda: NOW)
    queue.admit(_admission(ISSUE_X, chat=f"chat-{ISSUE_X}"))
    store.upsert_node(
        node_id=NODE_A, project_key=PROJECT, title="Predecessor", issue_id=ISSUE_X
    )
    database.execute(
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, "
        "created_at, updated_at) VALUES ('review-280', ?, ?, 'wake-280', "
        "'repo', 'branch', 1, 'sha-280', 'merged', 'merge-sha-280', ?, ?)",
        (PROJECT, ISSUE_X, NOW.isoformat(), NOW.isoformat()),
    )
    bind_node(
        database,
        node_id=NODE_A,
        execution_node=f"issue:{ISSUE_X}",
        completion={
            "kind": "review_merged",
            "review_id": "review-280",
            "reviewed_sha": "sha-280",
        },
        expected_revision=0,
        now=NOW,
    )

    queue.complete(ISSUE_X, reason="external delivery", evidence="merge-sha-280")

    assert _node_state(database, NODE_A) == "done"
    reconciled_before = database.scalar(
        "SELECT count(*) FROM events WHERE event_type='work_graph.reconciled'"
    )
    assert reconciled_before == 0

    path = Path(str(database.execute("PRAGMA database_list").fetchone()[2]))
    reopened = Database.open(path)
    try:
        result = tick(reopened, now=NOW)
        assert result == []
        reconciled_after = reopened.scalar(
            "SELECT count(*) FROM events WHERE event_type='work_graph.reconciled'"
        )
        assert reconciled_after == 0
    finally:
        reopened.close()
