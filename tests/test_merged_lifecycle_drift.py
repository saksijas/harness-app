"""INFRA-454: a merged, settled candidate takes its issue to Done, with no
hand repair.

Every case below uses a drifted shape read out of the live ledger on
2026-09-22 (``docs/infra-454-diagnosis.md``) and runs the production
convergence path: ``ReviewService.reconcile_terminal_ownership``, the
pass the daemon maintenance tick drives (INFRA-408).

* class B, unbound (INFRA-445, 1ALL-3537, and 38 more): the review is
  ``merged``, the settlement ``settled``, the issue at ``review``, the
  issue's one roadmap node ``running`` with no binding row, the
  assignment ``published`` and linked to an ``active`` development claim.
* class B, bound (INFRA-386, 382, 394, 385, 395, 398, 399, 403): the same,
  with the node bound to ``issue:<id>`` under a ``manual`` policy.
* class C (INFRA-426, 427): the issue's one node is ``planned`` and
  unbound.

Each converges to Done on one pass: node ``done``, assignment retired,
claim closed, lane cleanup requested. A merge that has not completed
(settlement not ``settled``), and genuinely outstanding work of the
same issue, still hold with nothing written.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.graph_lifecycle import bind_node_in
from hermes_orchestrator.project_work_graph import WorkGraphStore
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.integration.test_codex_merge_acceptance import NOW as HARNESS_NOW
from tests.integration.test_codex_merge_acceptance import Acceptance
from tests.test_completion_barrier import (
    _seed_admitted_issue,
    _wire_completion_barrier,
)
from tests.test_development_cap_hold import _everything
from tests.test_terminal_ownership_flow import (
    _assignment_state,
    _claim_state,
    _register_lease,
    _seed_merged_settled_review,
    _terminal_settled_count,
    _WorkingCustodian,
)

PROJECT = "demo"
ISSUE = "ENG-454"
REVIEW_ID = "review:demo:evt-454"
REVIEWED_SHA = "977bc585".ljust(40, "5")
MERGE_SHA = "8bc9c127".ljust(40, "7")
NODE_ID = "roadmap:eng-454"


@pytest.fixture
def acceptance(tmp_path: Path) -> Iterator[Acceptance]:
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def _seed_drift(
    acceptance: Acceptance,
    *,
    node_state: str,
    bound: bool,
    settlement_state: str = "settled",
) -> dict[str, str]:
    """The live drifted shape, by durable rows, in the order production
    writes them: admission, the roadmap node (``work-graph upsert``, which
    sets ``issue_id`` and binds nothing), the lane's development claim and
    its linked ``published`` assignment, the worktree lease, then the
    merged review and its settlement. Nothing marks the issue Done."""

    _wire_completion_barrier(acceptance)
    leases = WorktreeLeases(acceptance.database, acceptance.events)
    acceptance.service.worktrees = leases
    acceptance.service.lease_transfer = leases
    acceptance.service.custodian = _WorkingCustodian(acceptance.database)
    acceptance.service.ci_policy = lambda _project_key: "none"

    _seed_admitted_issue(
        acceptance.database, issue_id=ISSUE, state=IssueState.REVIEW.value
    )
    WorkGraphStore(
        acceptance.database, events=acceptance.events, now=lambda: HARNESS_NOW
    ).upsert_node(
        node_id=NODE_ID,
        project_key=PROJECT,
        title=f"roadmap for {ISSUE}",
        issue_id=ISSUE,
        state=node_state,
    )
    if bound:
        with acceptance.database.transaction() as connection:
            bind_node_in(
                connection,
                node_id=NODE_ID,
                execution_node=f"issue:{ISSUE}",
                completion={"kind": "manual"},
                expected_revision=0,
                now=HARNESS_NOW,
            )
    claim_id = (
        WorkClaims(acceptance.database, events=acceptance.events)
        .open(
            project_key=PROJECT, issue_id=ISSUE, cell_id="cell-454", role="development"
        )
        .claim_id
    )
    with acceptance.database.transaction() as connection:
        assignment = acceptance.assignments.publish_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            cell_id="cell-454",
            session_id="session-454",
            profile_alias="max-a",
            instruction_id="chat-454",
            queue_transition="queued->in_development",
            work_claim_id=claim_id,
        )
    assert assignment is not None
    lease = _register_lease(acceptance, ISSUE)
    _seed_merged_settled_review(
        acceptance.database,
        review_id=REVIEW_ID,
        issue_id=ISSUE,
        event_id="evt-454",
        reviewed_sha=REVIEWED_SHA,
        merge_sha=MERGE_SHA,
        stamp=HARNESS_NOW.isoformat(),
    )
    if settlement_state != "settled":
        acceptance.database.execute(
            "UPDATE merge_settlements SET state = ? WHERE settlement_id = ?",
            (settlement_state, REVIEW_ID),
        )
    return {
        "claim_id": claim_id,
        "assignment_id": assignment.assignment_id,
        "lease_id": lease.lease_id,
    }


def _node_state(acceptance: Acceptance, node_id: str = NODE_ID) -> str:
    return str(
        acceptance.database.scalar(
            "SELECT state FROM work_nodes WHERE node_id = ?", (node_id,)
        )
    )


def _lease(acceptance: Acceptance, lease_id: str) -> Any:
    return acceptance.database.execute(
        "SELECT state, cleanup_requested_at FROM worktree_leases WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()


def _issue_completed_events(acceptance: Acceptance) -> int:
    return int(
        acceptance.database.scalar(
            "SELECT count(*) FROM events WHERE aggregate_id = ? "
            "AND event_type = 'issue.transitioned' "
            "AND json_extract(payload_json, '$.to') = 'done'",
            (ISSUE,),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("node_state", "bound"),
    [
        pytest.param("running", False, id="class-B-unbound-INFRA-445"),
        pytest.param("running", True, id="class-B-bound-INFRA-386"),
        pytest.param("planned", False, id="class-C-unbound-INFRA-426"),
    ],
)
async def test_the_reconcile_pass_converges_each_drifted_shape_to_done(
    acceptance: Acceptance, node_state: str, bound: bool
) -> None:
    rows = _seed_drift(acceptance, node_state=node_state, bound=bound)
    assert _node_state(acceptance) == node_state

    touched = await acceptance.service.reconcile_terminal_ownership(PROJECT)

    assert touched == (ISSUE,)
    assert acceptance.queue.get(ISSUE).state is IssueState.DONE
    assert _issue_completed_events(acceptance) == 1
    assert _node_state(acceptance) == "done"
    assert _assignment_state(acceptance.database, rows["assignment_id"]) == (
        "superseded"
    )
    assert _claim_state(acceptance.database, rows["claim_id"]) == "closed"
    assert _terminal_settled_count(acceptance.database, ISSUE) == 1
    assert _lease(acceptance, rows["lease_id"])["cleanup_requested_at"] is not None
    assert [
        target
        for target in acceptance.linear.targets
        if target[0] == ISSUE and target[1] == "Done"
    ] != []

    # The next tick writes nothing.
    after = _everything(acceptance)
    assert await acceptance.service.reconcile_terminal_ownership(PROJECT) == ()
    assert _everything(acceptance) == after


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settlement_state", ["recorded", "merging", "merged", "failed"]
)
async def test_a_merge_that_did_not_complete_is_never_marked_done(
    acceptance: Acceptance, settlement_state: str
) -> None:
    """The review says ``merged`` but its settlement never reached
    ``settled``: the merge effect is not proven complete, so the pass
    selects nothing and writes nothing."""

    rows = _seed_drift(
        acceptance,
        node_state="running",
        bound=False,
        settlement_state=settlement_state,
    )
    before = _everything(acceptance)

    touched = await acceptance.service.reconcile_terminal_ownership(PROJECT)

    assert touched == ()
    assert _everything(acceptance) == before
    assert acceptance.queue.get(ISSUE).state is IssueState.REVIEW
    assert _node_state(acceptance) == "running"
    assert _assignment_state(acceptance.database, rows["assignment_id"]) == (
        "published"
    )
    assert _claim_state(acceptance.database, rows["claim_id"]) == "active"


@pytest.mark.asyncio
async def test_a_ci_escalated_merge_stays_in_development(
    acceptance: Acceptance,
) -> None:
    """1ALL-3538/3567: a post-merge CI failure escalated by INFRA-249
    rewinds the review ``merged`` -> ``qa_rejected`` and the issue to
    ``in_development`` so the lead owes a fix. That is rework, not drift,
    and this pass leaves it alone."""

    rows = _seed_drift(acceptance, node_state="running", bound=False)
    acceptance.database.execute(
        "UPDATE reviews SET state = 'qa_rejected', reason = 'ci_escalated: x' "
        "WHERE review_id = ?",
        (REVIEW_ID,),
    )
    acceptance.database.execute(
        "UPDATE admitted_issues SET state = 'in_development' WHERE issue_id = ?",
        (ISSUE,),
    )
    before = _everything(acceptance)

    assert await acceptance.service.reconcile_terminal_ownership(PROJECT) == ()

    assert _everything(acceptance) == before
    assert acceptance.queue.get(ISSUE).state is IssueState.IN_DEVELOPMENT
    assert _claim_state(acceptance.database, rows["claim_id"]) == "active"


@pytest.mark.asyncio
async def test_a_second_active_node_of_the_same_issue_still_holds(
    acceptance: Acceptance,
) -> None:
    """Only the issue's own node is exempt. With two unbound nodes neither
    is the own node (ambiguous), so the finalizer holds on the first one,
    with zero writes to ownership, and the hold is recorded."""

    rows = _seed_drift(acceptance, node_state="running", bound=False)
    WorkGraphStore(
        acceptance.database, events=acceptance.events, now=lambda: HARNESS_NOW
    ).upsert_node(
        node_id="roadmap:eng-454-extra",
        project_key=PROJECT,
        title="more scope",
        issue_id=ISSUE,
        state="running",
    )

    await acceptance.service.reconcile_terminal_ownership(PROJECT)

    assert acceptance.queue.get(ISSUE).state is IssueState.REVIEW
    assert _node_state(acceptance) == "running"
    assert _node_state(acceptance, "roadmap:eng-454-extra") == "running"
    assert _assignment_state(acceptance.database, rows["assignment_id"]) == (
        "published"
    )
    assert _claim_state(acceptance.database, rows["claim_id"]) == "active"
    held = acceptance.database.scalar(
        "SELECT json_extract(request_json, '$.reason') FROM external_effects "
        "WHERE adapter = 'completion_barrier' AND target = ?",
        (ISSUE,),
    )
    assert held == f"ownership_held:work_node_active:{NODE_ID}"


@pytest.mark.asyncio
async def test_a_cancelled_sibling_does_not_hide_the_own_node(
    acceptance: Acceptance,
) -> None:
    """INFRA-439's live shape: a cancelled stray node (``roadmap:ao-``)
    carries the same issue id. It is never the own node and never
    blocks, so the real node still converges."""

    _seed_drift(acceptance, node_state="running", bound=False)
    WorkGraphStore(
        acceptance.database, events=acceptance.events, now=lambda: HARNESS_NOW
    ).upsert_node(
        node_id="roadmap:eng-",
        project_key=PROJECT,
        title="stray",
        issue_id=ISSUE,
        state="cancelled",
    )

    await acceptance.service.reconcile_terminal_ownership(PROJECT)

    assert acceptance.queue.get(ISSUE).state is IssueState.DONE
    assert _node_state(acceptance) == "done"
    assert _node_state(acceptance, "roadmap:eng-") == "cancelled"
