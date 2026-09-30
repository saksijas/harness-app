"""INFRA-408: a busy seat still gets its offer, and a merged issue
self-heals to Done on the daemon's own cadence.

Both halves of the September 20-21 outage, proven through the real
production entry points against migrated SQLite databases.

1. **No retry loop, and no new cap.** ``cli._dispatch_idle_lead``'s
   ``development_lane_saturated`` precheck measured WORKERS, which an
   issue dispatch never takes (INFRA-359). Deleting it is the whole
   fix: at a turn boundary with the WORKER cap genuinely full and six
   non-executing issues sitting in review, the seventh queued issue is
   offered ONCE, and further boundaries re-offer nothing. No
   issue-count cap was added -- see ``docs/infra-408-candidate-notes.md``
   for why counting ``review`` would have re-created INFRA-358.

2. **The self-heal.** An issue's OWN bound roadmap node is completed BY
   its Done write, so reporting that node as a blocking residual made
   the issue's completion its own prerequisite -- the deadlock that
   stranded 1ALL-3340, 3042, 2986 and 3027 at ``review`` for hours
   (and 1ALL-3434, fixed by hand). With that one node skipped, the
   EXISTING ``ReviewService.reconcile_terminal_ownership`` pass
   converges the whole shape -- Done, the bound node, the worktree
   writer and the Linear Done projection -- and it now rides the daemon
   maintenance tick, so it converges even while the Codex App Server is
   unreachable.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import (
    admit_bound_in,
    bind_node_in,
    node_settled_by_issue_completion_in,
)
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    roadmap_node_id,
)
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.residual_completion import observe_residuals
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.integration.test_codex_merge_acceptance import NOW as HARNESS_NOW
from tests.integration.test_codex_merge_acceptance import Acceptance
from tests.test_completion_barrier import (
    _seed_admitted_issue,
    _wire_completion_barrier,
)
from tests.test_terminal_ownership_flow import (
    _claim_state,
    _publish_and_acknowledge,
    _register_lease,
    _seed_merged_settled_review,
    _terminal_settled_count,
    _WorkingCustodian,
)

PROJECT = "demo"
NOW = datetime(2026, 9, 21, 3, 0, tzinfo=UTC)
STAMP = NOW.isoformat()
MERGE_SHA = "d" * 40
REVIEWED_SHA = "c" * 40


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def acceptance(tmp_path: Path) -> Iterator[Acceptance]:
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


# =====================================================================
# 1. root cause: an issue's own bound node is not its own residual
# =====================================================================


def _seed_review(
    database: Database,
    *,
    review_id: str,
    issue_id: str,
    state: str = "merged",
    merge_sha: str | None = MERGE_SHA,
    reviewed_sha: str = REVIEWED_SHA,
    project_key: str = PROJECT,
) -> None:
    database.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, 'org/repo', 'branch-1', 7, ?, ?, ?, "
        "NULL, NULL, ?, ?)",
        (
            review_id,
            project_key,
            issue_id,
            f"event-{review_id}",
            reviewed_sha,
            state,
            merge_sha,
            STAMP,
            STAMP,
        ),
    )


def _seed_settlement(
    database: Database,
    *,
    settlement_id: str,
    issue_id: str,
    state: str = "settled",
    candidate_sha: str = REVIEWED_SHA,
    merge_sha: str | None = MERGE_SHA,
    project_key: str = PROJECT,
) -> None:
    database.execute(
        "INSERT INTO merge_settlements("
        "settlement_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, base_sha, candidate_sha, thread_id, thread_generation, "
        "manifest_version, path, state, merge_sha, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, 'org/repo', 'branch-1', 7, ?, ?, ?, 1, 1, "
        "'guarded', ?, ?, ?, ?)",
        (
            settlement_id,
            project_key,
            issue_id,
            f"event-{settlement_id}",
            "b" * 40,
            candidate_sha,
            f"thread-{settlement_id}",
            state,
            merge_sha,
            STAMP,
            STAMP,
        ),
    )


def _bind_roadmap_node(
    database: Database,
    *,
    issue_id: str,
    completion: dict[str, Any] | None = None,
    project_key: str = PROJECT,
) -> str:
    """Admit ``issue_id`` bound to its own roadmap node, exactly as
    ``queue-add --roadmap-node`` does -- default completion policy
    ``{"kind": "manual"}``, the shape every live pr2-reboot binding
    carries."""

    node_id = roadmap_node_id(issue_id.lower())
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id=node_id,
        project_key=project_key,
        title=f"roadmap for {issue_id}",
    )
    queue = QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={project_key},
        now=lambda: NOW,
    )
    with database.transaction() as connection:
        admit_bound_in(
            connection,
            queue=queue,
            request=AdmissionRequest(
                issue_id=issue_id,
                project_key=project_key,
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"instruction-{issue_id}",
            ),
            node_id=node_id,
            completion=completion or {"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
    return node_id


def _set_issue_state(database: Database, issue_id: str, state: str) -> None:
    database.execute(
        "UPDATE admitted_issues SET state = ?, updated_at = ? WHERE issue_id = ?",
        (state, STAMP, issue_id),
    )


def _seed_stranded_merge(
    database: Database,
    *,
    issue_id: str = "STUCK-1",
    review_id: str = "review-stuck-1",
    completion: dict[str, Any] | None = None,
) -> str:
    """The exact stranded shape read out of the live ledger on
    2026-09-21: an admitted issue at ``review``, its newest review
    ``merged`` with a real merge sha, a ``settled`` settlement proving
    that exact review, and a ``manual``-bound roadmap node still
    ``planned``."""

    node_id = _bind_roadmap_node(database, issue_id=issue_id, completion=completion)
    _set_issue_state(database, issue_id, IssueState.REVIEW.value)
    _seed_review(database, review_id=review_id, issue_id=issue_id)
    _seed_settlement(database, settlement_id=review_id, issue_id=issue_id)
    return node_id


def test_the_bound_node_of_a_merged_issue_is_not_its_own_residual(
    database: Database,
) -> None:
    """Root cause. The roadmap node bound to ``issue:<id>`` is completed
    BY that issue's own Done write (``graph_lifecycle.
    complete_bound_node_in``, in the SAME transaction as the
    ``admitted_issues`` update), so reporting it as a blocking residual
    made the issue's completion its own prerequisite -- and only a human
    running ``completion-dispose --disposition obsolete`` could break
    the cycle."""

    node_id = _seed_stranded_merge(database)

    inventory = observe_residuals(
        database, project_key=PROJECT, issue_id="STUCK-1", now=lambda: NOW
    )

    assert node_id not in {residual.identity for residual in inventory.blocking}
    assert inventory.blocking == ()


def test_a_node_short_of_its_review_proof_still_blocks(
    database: Database,
) -> None:
    """The guard is dropped only for the case that cannot occur. A
    ``review_merged`` policy the reviews table does not prove at the
    exact bound sha is NOT settled by the issue's Done write
    (``complete_bound_node_in`` defers it), so it is still a blocking
    residual.

    (A ``verification_receipt`` policy cannot be reached here at all:
    ``bind_node_in`` binds one only to the non-dispatching executor
    ``verification:<gate_id>``, never to ``issue:<id>``, so no issue's
    own bound node can carry it.)
    """

    # A real, superseded (terminal, so not itself a residual) review at
    # its own sha -- what the node is bound to prove, and never will.
    _seed_review(
        database,
        review_id="review-superseded",
        issue_id="STUCK-1",
        state="superseded",
        merge_sha=None,
        reviewed_sha="a" * 40,
    )
    node_id = _bind_roadmap_node(
        database,
        issue_id="STUCK-1",
        completion={
            "kind": "review_merged",
            "review_id": "review-superseded",
            "reviewed_sha": "a" * 40,
        },
    )
    _set_issue_state(database, "STUCK-1", IssueState.REVIEW.value)
    _seed_review(database, review_id="review-stuck-1", issue_id="STUCK-1")
    _seed_settlement(database, settlement_id="review-stuck-1", issue_id="STUCK-1")

    inventory = observe_residuals(
        database, project_key=PROJECT, issue_id="STUCK-1", now=lambda: NOW
    )

    assert node_id in {residual.identity for residual in inventory.blocking}


def test_an_unbound_node_of_the_same_issue_still_blocks(
    database: Database,
) -> None:
    """Only the ONE node the completion settles is skipped."""

    _seed_stranded_merge(database)
    WorkGraphStore(database, events=EventStore(database), now=lambda: NOW).upsert_node(
        node_id="roadmap:extra",
        project_key=PROJECT,
        title="extra scope",
        issue_id="STUCK-1",
    )

    inventory = observe_residuals(
        database, project_key=PROJECT, issue_id="STUCK-1", now=lambda: NOW
    )

    assert "roadmap:extra" in {residual.identity for residual in inventory.blocking}


def test_two_bound_nodes_name_the_same_settled_node_on_every_read(
    database: Database,
) -> None:
    """``work_node_bindings.execution_node`` is not unique, so an issue
    CAN carry more than one binding. ``_issue_bound_node_row``'s
    ``ORDER BY n.node_id LIMIT 1`` makes which one is skipped a durable
    identity rather than a query-plan accident, and the SECOND bound
    node is still a blocking residual -- so the issue is held, not
    silently completed with outstanding graph work."""

    first = _seed_stranded_merge(database)
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    second = "roadmap:stuck-1-b"
    store.upsert_node(
        node_id=second,
        project_key=PROJECT,
        title="second bound scope",
        issue_id="STUCK-1",
    )
    with database.transaction() as connection:
        bind_node_in(
            connection,
            node_id=second,
            execution_node="issue:STUCK-1",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )

    named = [
        node_settled_by_issue_completion_in(
            database, project_key=PROJECT, issue_id="STUCK-1"
        )
        for _ in range(2)
    ]
    assert named == [first, first]
    assert first < second

    inventory = observe_residuals(
        database, project_key=PROJECT, issue_id="STUCK-1", now=lambda: NOW
    )
    blocking = {residual.identity for residual in inventory.blocking}
    assert first not in blocking
    assert second in blocking


# =====================================================================
# 2. the existing reconcile pass converges the whole stranded shape
# =====================================================================

ISSUE = "ENG-408"
REVIEW_ID = "review:demo:evt-408"
FLOW_REVIEWED_SHA = "408408".ljust(40, "4")
FLOW_MERGE_SHA = "e08408".ljust(40, "8")


def _bind_planned_node(
    acceptance: Acceptance,
    *,
    issue_id: str,
    node_id: str,
    completion: dict[str, Any] | None = None,
) -> str:
    """Bind a still-``planned`` roadmap node to an ALREADY admitted
    issue, the shape ``queue-add --roadmap-node`` leaves behind."""

    WorkGraphStore(
        acceptance.database, events=acceptance.events, now=lambda: HARNESS_NOW
    ).upsert_node(
        node_id=node_id,
        project_key=PROJECT,
        title=f"roadmap for {issue_id}",
        issue_id=issue_id,
    )
    with acceptance.database.transaction() as connection:
        bind_node_in(
            connection,
            node_id=node_id,
            execution_node=f"issue:{issue_id}",
            completion=completion or {"kind": "manual"},
            expected_revision=0,
            now=HARNESS_NOW,
        )
    return node_id


def _node_state(acceptance: Acceptance, node_id: str) -> str:
    return str(
        acceptance.database.scalar(
            "SELECT state FROM work_nodes WHERE node_id = ?", (node_id,)
        )
    )


def _lease_row(acceptance: Acceptance, lease_id: str) -> Any:
    return acceptance.database.execute(
        "SELECT state, writer_role FROM worktree_leases WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()


def _linear_done_effects(acceptance: Acceptance, issue_id: str) -> int:
    """Durable ``ExternalEffectStore`` rows proving the Linear Done
    projection was journaled and applied -- what makes the projection
    replayable after an outage, and exactly what a second, weaker
    completer would have skipped."""

    return int(
        acceptance.database.scalar(
            "SELECT count(*) FROM external_effects WHERE adapter = 'linear' "
            "AND target = ? AND state = 'completed'",
            (issue_id,),
        )
    )


def _everything(acceptance: Acceptance) -> dict[str, int]:
    return {
        table: int(acceptance.database.scalar(f"SELECT count(*) FROM {table}"))
        for table in (
            "admitted_issues",
            "work_nodes",
            "work_node_bindings",
            "reviews",
            "merge_settlements",
            "worktree_leases",
            "work_claims",
            "lead_assignments",
            "external_effects",
            "residual_dispositions",
            "events",
        )
    }


def _seed_live_stranded_shape(acceptance: Acceptance) -> tuple[str, str, str]:
    """The exact 2026-09-20 shape, by durable rows: review ``merged``,
    settlement ``settled``, bound roadmap node ``planned`` under a
    ``manual`` policy, the issue at ``review``, and the worktree lease's
    exclusive writer still held by the Merger role (``sol``) at the
    merged candidate's sha.

    Returns ``(node_id, claim_id, lease_id)``.
    """

    _wire_completion_barrier(acceptance)
    leases = WorktreeLeases(acceptance.database, acceptance.events)
    acceptance.service.worktrees = leases
    acceptance.service.lease_transfer = leases
    acceptance.service.custodian = _WorkingCustodian(acceptance.database)
    # The harness's ``CiWindow`` defaults its policy to ``circleci``
    # (``ci_window.py:410``), under which INFRA-249's CI custody
    # deliberately KEEPS the writer on ``sol`` until
    # ``settle_ci_outcomes`` resolves the merged head. That hold is
    # correct and is not what INFRA-408 is about, so this fixture
    # declares the no-CI project shape -- the one in which the writer
    # is supposed to come back at settlement and was observed stuck.
    acceptance.service.ci_policy = lambda _project_key: "none"

    _seed_admitted_issue(
        acceptance.database, issue_id=ISSUE, state=IssueState.REVIEW.value
    )
    node_id = _bind_planned_node(acceptance, issue_id=ISSUE, node_id="roadmap:eng-408")
    _seed_merged_settled_review(
        acceptance.database,
        review_id=REVIEW_ID,
        issue_id=ISSUE,
        event_id="evt-408",
        reviewed_sha=FLOW_REVIEWED_SHA,
        merge_sha=FLOW_MERGE_SHA,
        stamp=HARNESS_NOW.isoformat(),
    )
    _publish_and_acknowledge(
        acceptance,
        ISSUE,
        cell_id="cell-408",
        session_id="session-408",
        instruction_id="chat-408",
    )
    claim_id = (
        WorkClaims(acceptance.database, events=acceptance.events)
        .open(
            project_key=PROJECT,
            issue_id=ISSUE,
            cell_id="cell-408",
            role="development",
        )
        .claim_id
    )
    lease = _register_lease(acceptance, ISSUE)
    # The writer the Merger took at submission and never gave back --
    # the "worktree writer stuck with the Merger role" half of the
    # stranded shape.
    acceptance.database.execute(
        "UPDATE worktree_leases SET writer_role = 'sol', "
        "submitted_candidate_sha = ? WHERE lease_id = ?",
        (FLOW_REVIEWED_SHA, lease.lease_id),
    )
    return node_id, claim_id, lease.lease_id


@pytest.mark.asyncio
async def test_one_existing_reconcile_pass_converges_the_stranded_shape(
    acceptance: Acceptance,
) -> None:
    """Normal success. ONE pass of the EXISTING ``resume_settlements``
    boundary -- no new completer -- takes the issue to Done, completes
    its bound node, returns the worktree writer to the Implementer, and
    records the durable Linear Done projection effect. Replay writes
    nothing."""

    node_id, claim_id, lease_id = _seed_live_stranded_shape(acceptance)

    assert acceptance.queue.get(ISSUE).state is IssueState.REVIEW
    assert _node_state(acceptance, node_id) == "planned"
    assert _lease_row(acceptance, lease_id)["writer_role"] == "sol"
    assert _linear_done_effects(acceptance, ISSUE) == 0

    await acceptance.service.resume_settlements(PROJECT)

    assert acceptance.queue.get(ISSUE).state is IssueState.DONE
    assert _node_state(acceptance, node_id) == "done"
    assert _claim_state(acceptance.database, claim_id) == "closed"
    assert _terminal_settled_count(acceptance.database, ISSUE) == 1
    # The writer is back with the Implementer and the lane is settled
    # through the custodian chain -- neither needed an operator.
    assert _lease_row(acceptance, lease_id)["writer_role"] == "fable"
    # The lease itself stays ``active`` with the Implementer holding the
    # writer: once the writer is back, whether the checkout is reclaimed
    # is the custodian's own obligation-based decision, not this pass's.
    assert _lease_row(acceptance, lease_id)["state"] == "active"
    # Linear reaches Done through the durable, replayable effect row --
    # the thing a second completer racing this pass would have skipped.
    done_targets = [
        target
        for target in acceptance.linear.targets
        if target[0] == ISSUE and target[1] == "Done"
    ]
    assert len(done_targets) == 1
    assert _linear_done_effects(acceptance, ISSUE) == 1

    after = _everything(acceptance)

    await acceptance.service.resume_settlements(PROJECT)

    assert _everything(acceptance) == after
    assert _terminal_settled_count(acceptance.database, ISSUE) == 1
    assert [
        target
        for target in acceptance.linear.targets
        if target[0] == ISSUE and target[1] == "Done"
    ] == done_targets


@pytest.mark.asyncio
async def test_genuinely_outstanding_work_still_holds_the_issue(
    acceptance: Acceptance,
) -> None:
    """The completion barrier is still the gate. A SECOND roadmap node
    of the same issue that the issue's Done write does not settle -- an
    unbound sibling, and a bound one whose ``review_merged`` policy the
    reviews table does not prove -- keeps the issue at ``review`` with
    ``completion.scope_required``, and writes nothing to it."""

    node_id, _claim_id, lease_id = _seed_live_stranded_shape(acceptance)
    WorkGraphStore(
        acceptance.database, events=acceptance.events, now=lambda: HARNESS_NOW
    ).upsert_node(
        node_id="roadmap:eng-408-sibling",
        project_key=PROJECT,
        title="unbound sibling scope",
        issue_id=ISSUE,
    )
    # A real, still-unmerged review of the same issue at its own sha:
    # ``bind_node_in`` accepts the policy (project/issue/sha match), and
    # ``_issue_done_settles_bound_node`` defers the node because the
    # review is not ``merged`` -- so it is genuinely outstanding work.
    unproven_sha = "0" * 40
    acceptance.database.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, merge_sha, reason, projection_json, "
        "created_at, updated_at"
        ") VALUES (?, ?, ?, 'evt-408-open', 'j-paterson/demo', "
        "'feature/eng-408-open', 901, ?, 'approved', NULL, NULL, NULL, ?, ?)",
        (
            "review:demo:evt-408-open",
            PROJECT,
            ISSUE,
            unproven_sha,
            HARNESS_NOW.isoformat(),
            HARNESS_NOW.isoformat(),
        ),
    )
    _bind_planned_node(
        acceptance,
        issue_id=ISSUE,
        node_id="roadmap:eng-408-unproven",
        completion={
            "kind": "review_merged",
            "review_id": "review:demo:evt-408-open",
            "reviewed_sha": unproven_sha,
        },
    )

    await acceptance.service.resume_settlements(PROJECT)

    assert acceptance.queue.get(ISSUE).state is IssueState.REVIEW
    assert _node_state(acceptance, node_id) == "planned"
    assert _node_state(acceptance, "roadmap:eng-408-sibling") == "planned"
    assert _node_state(acceptance, "roadmap:eng-408-unproven") == "planned"
    assert [
        target
        for target in acceptance.linear.targets
        if target[0] == ISSUE and target[1] == "Done"
    ] == []
    held = acceptance.database.execute(
        "SELECT request_json FROM external_effects "
        "WHERE adapter = 'completion_barrier' AND target = ?",
        (ISSUE,),
    ).fetchall()
    assert held, "the barrier must record why it held the issue"
    assert all(
        json.loads(row["request_json"])["result"] == "scope_required" for row in held
    )
    # The writer still comes back: ``_settle_merge``'s own contract is
    # that write authority over the merged worktree returns to the
    # Implementer when the merge settles, whether or not the ISSUE
    # reaches Done. The hold is on the issue, not on the checkout.
    assert _lease_row(acceptance, lease_id)["writer_role"] == "fable"


# =====================================================================
# 3. cadence: the daemon tick converges with Codex unreachable
# =====================================================================


class _UnreachableAppServer:
    """A Codex App Server that is DOWN: every RPC surface raises.

    The live pr2-reboot condition. ``MergerSession._recover`` calls
    ``resume_settlements`` only inside ``if opened:``, so a project
    routed to this Merger never reaches the convergence pass at all
    while the server is unreachable -- which is why INFRA-408 wires the
    existing ``reconcile_terminal_ownership`` into the owner-free part
    of ``cli._run_daemon``'s maintenance tick.
    """

    def __init__(self) -> None:
        self.attempts = 0

    def _down(self, *args: object, **kwargs: object) -> None:
        self.attempts += 1
        raise ConnectionRefusedError("codex app server is not running")

    start = _down
    request = _down
    notifications = _down
    close = _down


@pytest.mark.asyncio
async def test_the_daemon_tick_converges_while_codex_is_unreachable(
    acceptance: Acceptance,
) -> None:
    """The production cadence. ONE ``cli._run_daemon`` maintenance tick
    over a flow whose App Server is dead converges the stranded issue --
    Done, bound node, writer, Linear -- and never touches the RPC."""

    from types import SimpleNamespace

    from hermes_orchestrator.cli import _run_daemon
    from tests.test_supervisor import FakeService

    node_id, claim_id, lease_id = _seed_live_stranded_shape(acceptance)
    rpc = _UnreachableAppServer()
    flow = SimpleNamespace(
        rpc=rpc,
        reviews=acceptance.service,
        ci_settlement=None,
        turns=None,
    )

    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        merge_flow=flow,
        projects=(PROJECT,),
        database=acceptance.database,
    )

    assert rpc.attempts == 0
    assert acceptance.queue.get(ISSUE).state is IssueState.DONE
    assert _node_state(acceptance, node_id) == "done"
    assert _claim_state(acceptance.database, claim_id) == "closed"
    assert _lease_row(acceptance, lease_id)["writer_role"] == "fable"
    assert _linear_done_effects(acceptance, ISSUE) == 1

    after = _everything(acceptance)

    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        merge_flow=flow,
        projects=(PROJECT,),
        database=acceptance.database,
    )

    assert _everything(acceptance) == after


# =====================================================================
# 4. the acceptance: one offer at a full worker cap, then no retries
# =====================================================================


def _dispatch_retry_surface(state_dir: Path) -> tuple[int, ...]:
    """Everything a re-offered or re-refused idle dispatch would write.

    The issue's acceptance is "one held offer per blocked issue, not a
    repeating retry", so the proof is that these counts do not move
    across repeated turn boundaries.
    """

    database = Database.open(state_dir / "state.db")
    try:
        return (
            int(database.scalar("SELECT count(*) FROM lead_assignments")),
            int(database.scalar("SELECT count(*) FROM work_claims")),
            int(database.scalar("SELECT count(*) FROM worktree_leases")),
            int(
                database.scalar(
                    "SELECT count(*) FROM events WHERE event_type IN "
                    "('issue.started', 'issue_targeting.instruction', "
                    "'issue_target.composed', 'issue.targeted', "
                    "'assignment.published', 'assignment.replay_held')"
                )
            ),
        )
    finally:
        database.close()


_SIX_NON_EXECUTING = (
    # The live PR2 shape INFRA-358 was written for: three reviewed
    # aggregate members, a held review, a completed diagnostic and one
    # more. None of them holds a Builder worker.
    "review",
    "review",
    "review",
    "review",
    "in_development",
    "review",
)


def _seed_six_non_executing_issues(state_dir: Path) -> None:
    from tests.test_cli import _insert_occupying_issue

    state_db = Database.open(state_dir / "state.db")
    try:
        for index, state in enumerate(_SIX_NON_EXECUTING, start=1):
            _insert_occupying_issue(
                state_db,
                issue_id=f"INFRA-{index}",
                state=state,
                occupies=False,
            )
    finally:
        state_db.close()


def _fill_the_worker_cap(state_dir: Path, *, workers: int = 6) -> None:
    """Occupy every Builder worker slot with a LIVE child execution --
    the one quantity ``execution_occupancy.active_workers`` counts."""

    from tests.test_cli import _insert_live_worker
    from tests.test_lead_intake import SESSION

    state_db = Database.open(state_dir / "state.db")
    try:
        for worker in range(workers):
            _insert_live_worker(
                state_db, session_id=SESSION, child_id=f"child-{worker}"
            )
    finally:
        state_db.close()


def _finish_one_worker(state_dir: Path, *, child_id: str = "child-0") -> None:
    state_db = Database.open(state_dir / "state.db")
    try:
        with state_db.transaction() as connection:
            connection.execute(
                "UPDATE lead_children SET state = 'completed', "
                "completed_at = ? WHERE child_id = ?",
                (datetime.now(UTC).isoformat(), child_id),
            )
    finally:
        state_db.close()


def test_six_non_executing_issues_never_block_the_seventh_offer(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-408's acceptance, half one: the offer is made, exactly once.

    Six admitted issues sit in ``in_development``/``review`` holding no
    worker at all. The seventh, queued, dependency-ready issue is
    offered at the turn boundary, and THREE further boundaries write
    nothing more for it -- one held offer, never a repeating retry.

    This is also the boundary the deleted issue-count cap would have
    broken: at six occupied lanes a ``review``-counting cap parks the
    seventh forever, and only the Merger could clear it. Nothing counts
    issues, so the offer composes.
    """

    from tests.test_cli import (
        _idle_dispatch_counts,
        _IdleLinear,
        _patch_idle_linear,
        _poll_at_idle_boundary,
        _seed_idle_dispatch,
    )

    _repo_root, state_dir = configured_repo
    _seed_idle_dispatch(state_dir)
    linear = _IdleLinear()
    _patch_idle_linear(monkeypatch, linear)
    _seed_six_non_executing_issues(state_dir)

    first = _poll_at_idle_boundary(configured_repo, monkeypatch)

    assert first.exit_code == 0, first.output
    assert _idle_dispatch_counts(state_dir) == (0, 1, "queued")
    after_one_offer = _dispatch_retry_surface(state_dir)

    for _ in range(3):
        again = _poll_at_idle_boundary(configured_repo, monkeypatch)
        assert again.exit_code == 0, again.output

    assert _idle_dispatch_counts(state_dir) == (0, 1, "queued")
    assert _dispatch_retry_surface(state_dir) == after_one_offer
    assert linear.targets == []


def test_a_full_worker_cap_paces_without_retry_and_clears_itself(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-408's acceptance, half two: a real capacity wait costs
    nothing and resolves itself.

    The seat is at its WORKER cap -- six live ``lead_children``
    executions -- behind the same six non-executing issues. Composing
    an issue target takes no worker, but ``scheduler.select_dispatch``
    still PACES the pass: with zero worker headroom it picks no fresh
    dispatch, while the issue's node stays eligible and unparked
    (INFRA-359's deliberate design -- pacing, never a refusal).

    What INFRA-408 changes is that this costs nothing: four turn
    boundaries in a row write NOTHING at all -- no assignment, no claim,
    no lease, no refusal or replay-hold event. Before the deletion,
    ``cli._dispatch_idle_lead``'s own ``development_lane_saturated``
    precheck answered first and returned at every single boundary, so
    the seat burned a turn on a condition that turn could not change
    (1ALL-3361). And the moment ONE child finishes, the very next
    boundary composes the offer -- no operator, no agent retry.
    """

    from tests.test_cli import (
        _idle_dispatch_counts,
        _IdleLinear,
        _patch_idle_linear,
        _poll_at_idle_boundary,
        _seed_idle_dispatch,
    )

    _repo_root, state_dir = configured_repo
    _seed_idle_dispatch(state_dir)
    linear = _IdleLinear()
    _patch_idle_linear(monkeypatch, linear)
    _seed_six_non_executing_issues(state_dir)
    _fill_the_worker_cap(state_dir)

    empty = _dispatch_retry_surface(state_dir)
    for _ in range(4):
        poll = _poll_at_idle_boundary(configured_repo, monkeypatch)
        assert poll.exit_code == 0, poll.output

    # The wait itself is free and leaves no trace to reconcile.
    assert _idle_dispatch_counts(state_dir) == (0, 0, "queued")
    assert _dispatch_retry_surface(state_dir) == empty

    # Capacity frees: one child finishes. Nothing else happens.
    _finish_one_worker(state_dir)

    resumed = _poll_at_idle_boundary(configured_repo, monkeypatch)

    assert resumed.exit_code == 0, resumed.output
    assert _idle_dispatch_counts(state_dir) == (0, 1, "queued")
    assert linear.targets == []
