"""INFRA-500: an issue leaving Done reopens the graph node its Done write
completed.

Reproduces 1ALL-3538 through the real flow: the merge settles the issue
Done and completes its roadmap node (INFRA-454), CI fails, and the real
``ci-repair-escalate`` CLI entry point returns the issue to development.
The reopen lives in ``QueueService._apply_transition`` -- the one write
path every issue transition takes -- so a same-scope return from Done
reopens the node too. Only a node the next Done write settles again (the
``manual`` policy, explicit or implicit) is reopened.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import tests.test_reviews as _reviews_tests
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.execution_occupancy import resolve_slot_limit
from hermes_orchestrator.graph_lifecycle import bind_node, bind_node_in
from hermes_orchestrator.project_work_graph import WorkGraphStore, build_graph
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.test_cli import _ci_custody_namespace, base_arguments, invoke
from tests.test_reviews import (
    GOOD,
    NOW,
    _assign,
    _circleci_policy,
    _hand_lease_to_sol,
    _next_event_id,
    _register_lease,
    _rework_manifest,
    _wire_real_lead_outbox,
    _wire_terminal_outcomes,
)

acceptance = _reviews_tests.acceptance  # the ReviewService harness fixture

OWN_NODE = "roadmap:eng-9-slice"
UNSTARTED = "roadmap:eng-10-follow-on"
RUNNING = "roadmap:eng-11-follow-on"
CANCELLED_FAILURE = CiCheck(
    outcome="failure",
    reason="workflow Preview Deployment (Platform) canceled",
    evidence=(
        "pipeline 27676 (1fef9652-07d8-4c68-b7bb-040c1d6a283c) "
        "workflow Preview Deployment (Platform) canceled",
        "job Approve Reset Preview DB (294175) canceled",
        "job Update Platform Preview Deployment (294181) canceled",
    ),
)


# --- the production-shaped merge flow, driven through the CLI -------------


def _flow_with_graph(
    tmp_path: Path, *, failure: CiCheck | None = None, bind: bool = False
) -> Any:
    """``tests/test_cli.py``'s ``_ci_custody_flow``, with the issue's
    roadmap node and two dependents imported before the merge."""

    from tests.integration.test_fable_ready_acceptance import (
        SHA_A,
        ProductionShapedFlow,
        merge_sha_for,
    )

    root = tmp_path / "flow"
    root.mkdir()
    flow = ProductionShapedFlow(root)
    asyncio.run(flow.merger.ensure_thread("demo"))
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    store = WorkGraphStore(flow.database, events=flow.events)
    store.upsert_node(
        node_id=OWN_NODE,
        project_key="demo",
        title="ENG-9 slice",
        issue_id="ENG-9",
        state="running",
    )
    for node_id in (UNSTARTED, RUNNING):
        store.upsert_node(node_id=node_id, project_key="demo", title=node_id)
        store.upsert_edge(from_node=OWN_NODE, to_node=node_id, project_key="demo")
    if bind:
        bind_node(
            flow.database,
            node_id=OWN_NODE,
            execution_node="issue:ENG-9",
            completion={"kind": "manual"},
            expected_revision=0,
            now=datetime.now(UTC),
        )
    emitted = asyncio.run(
        flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    )
    outcome = asyncio.run(
        flow.submit(
            "ENG-9", emitted.event.event_id, SHA_A, flow.verdict(SHA_A, branch, 14)
        )
    )
    assert outcome.kind == "merged"
    merge_sha = merge_sha_for(SHA_A)
    flow.ci.results[merge_sha] = failure or CiCheck(
        outcome="failure",
        reason="workflow build failed",
        evidence=("job unit-tests: failed",),
    )
    flow.window.reconcile_at_intake("demo")
    (failed,) = flow.window.failed_items("demo")
    packet = flow.window.failure_packet("demo", merge_sha)
    assert packet is not None
    flow.merger.register_ci_repair(
        "demo",
        merge_sha=merge_sha,
        repository=failed.repository,
        pr_number=failed.pr_number,
        candidate_branch=failed.candidate_branch,
        candidate_sha=failed.candidate_sha,
        packet=packet,
    )
    return flow, merge_sha


def _patch(monkeypatch: pytest.MonkeyPatch, flow: Any) -> None:
    import hermes_orchestrator.cli as cli_module

    monkeypatch.setattr(
        cli_module,
        "_open_merge_flow",
        lambda settings, runtime: _ci_custody_namespace(flow),
    )


def _escalate(configured_repo: tuple[Path, Path], merge_sha: str) -> Any:
    return invoke(
        [
            *base_arguments(configured_repo),
            "ci-repair-escalate",
            "--project",
            "demo",
            "--merge-sha",
            merge_sha,
            "--reason",
            "unit tests fail after merge",
            "--json",
        ]
    )


def _node(database: Any, node_id: str) -> Any:
    return database.execute(
        "SELECT state, parked_reason FROM work_nodes WHERE node_id = ?", (node_id,)
    ).fetchone()


def _issue_state(database: Any) -> str:
    return str(
        database.scalar("SELECT state FROM admitted_issues WHERE issue_id = 'ENG-9'")
    )


def _graph(database: Any) -> dict[str, Any]:
    graph = build_graph(
        database, "demo", now=datetime.now(UTC), slot_limit=resolve_slot_limit()
    )
    return {node.node_id: node for node in graph.nodes}


def _node_state_events(database: Any, node_id: str) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'work_graph.node_state' "
        "AND aggregate_id = ? ORDER BY sequence",
        (node_id,),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def test_escalation_reopens_the_node_and_regates_dependents(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flow, merge_sha = _flow_with_graph(tmp_path)
    try:
        _patch(monkeypatch, flow)
        db = flow.database
        # The merge settled the issue Done and completed its node; one
        # dependent was then released and started.
        assert _issue_state(db) == "done"
        assert _node(db, OWN_NODE)["state"] == "done"
        assert _graph(db)[UNSTARTED].state == "ready"
        WorkGraphStore(db, events=flow.events).set_state(
            RUNNING, "running", expected_state="planned"
        )

        result = _escalate(configured_repo, merge_sha)

        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout)["state"] == "escalated"
        assert _issue_state(db) == "in_development"
        reopened = _node(db, OWN_NODE)
        assert reopened["state"] == "running"
        assert reopened["parked_reason"] is None
        last = _node_state_events(db, OWN_NODE)[-1]
        assert last["state"] == "running"
        assert last["reason"].startswith("ci_escalated ")
        graph = _graph(db)
        assert graph[UNSTARTED].state == "planned"
        assert graph[UNSTARTED].parked_reason == f"waiting on {OWN_NODE}"
        assert _node(db, RUNNING)["state"] == "running"

        # Replay: the same escalation writes nothing to the graph.
        before = [
            dict(row) for row in db.execute("SELECT * FROM work_nodes ORDER BY node_id")
        ]
        events_before = len(_node_state_events(db, OWN_NODE))
        replay = _escalate(configured_repo, merge_sha)
        assert replay.exit_code == 0, replay.stderr
        assert json.loads(replay.stdout)["state"] == "unchanged"
        assert before == [
            dict(row) for row in db.execute("SELECT * FROM work_nodes ORDER BY node_id")
        ]
        assert len(_node_state_events(db, OWN_NODE)) == events_before
    finally:
        flow.close()


def test_undoing_a_false_escalation_completes_the_node_again(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-446's undo (``ci-settle`` -> ``reclassify_stopped_ci_
    failure``) returns the issue to Done, whose Done write completes the
    reopened node, and the dependent is released again."""

    flow, merge_sha = _flow_with_graph(tmp_path, failure=CANCELLED_FAILURE)
    try:
        _patch(monkeypatch, flow)
        db = flow.database
        assert _escalate(configured_repo, merge_sha).exit_code == 0
        assert _node(db, OWN_NODE)["state"] == "running"
        assert _graph(db)[UNSTARTED].state == "planned"
        flow.ci.results[merge_sha] = CiCheck(
            outcome="success",
            reason="no workflow failed (1 canceled without a failed job)",
            evidence=("workflow canceled without a failed job",),
        )

        settled = invoke(
            [
                *base_arguments(configured_repo),
                "ci-settle",
                "--project",
                "demo",
                "--json",
            ]
        )

        assert settled.exit_code == 0, settled.stderr
        assert json.loads(settled.stdout)["reclassified_failures"] == [merge_sha]
        assert _issue_state(db) == "done"
        assert _node(db, OWN_NODE)["state"] == "done"
        assert _graph(db)[UNSTARTED].state == "ready"
    finally:
        flow.close()


def test_an_explicitly_bound_manual_node_is_reopened(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flow, merge_sha = _flow_with_graph(tmp_path, bind=True)
    try:
        _patch(monkeypatch, flow)
        db = flow.database
        assert _node(db, OWN_NODE)["state"] == "done"

        assert _escalate(configured_repo, merge_sha).exit_code == 0

        assert _node(db, OWN_NODE)["state"] == "running"
        binding = db.execute(
            "SELECT execution_node, completion_json FROM work_node_bindings "
            "WHERE node_id = ?",
            (OWN_NODE,),
        ).fetchone()
        assert binding["execution_node"] == "issue:ENG-9"
        assert json.loads(binding["completion_json"]) == {"kind": "manual"}
    finally:
        flow.close()


# --- the ReviewService harness, for policies and prior states -------------


async def _merged_then_failed(harness: Any, *, before_merge: Any = None) -> Any:
    """``tests/test_reviews.py``'s ``_merged_then_failed``, with a hook to
    shape the graph before the merge."""

    _wire_terminal_outcomes(harness)
    _circleci_policy(harness)
    _assign(harness, issue_id="ENG-9")
    harness.service.lease_transfer = WorktreeLeases(
        harness.database, harness.events, now=lambda: NOW
    )
    _register_lease(harness, issue_id="ENG-9")
    harness.ci_outbox = _wire_real_lead_outbox(harness)
    if before_merge is not None:
        before_merge()
    outcome = await harness.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    harness.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed", evidence=("job a",)
    )
    assert harness.window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    return outcome


def _escalate_in(harness: Any, merge_sha: str) -> None:
    with harness.database.transaction() as connection:
        harness.service.escalate_ci_failure_in(
            connection, "demo", merge_sha, reason="unit tests fail after merge"
        )


def _store(harness: Any) -> WorkGraphStore:
    return WorkGraphStore(harness.database, events=harness.events, now=lambda: NOW)


def _own_node(harness: Any) -> None:
    _store(harness).upsert_node(
        node_id=OWN_NODE,
        project_key="demo",
        title="ENG-9 slice",
        issue_id="ENG-9",
        state="running",
    )


@pytest.mark.asyncio
async def test_a_rework_merge_completes_the_reopened_node(acceptance: Any) -> None:
    outcome = await _merged_then_failed(
        acceptance, before_merge=lambda: _own_node(acceptance)
    )
    assert _node(acceptance.database, OWN_NODE)["state"] == "done"
    _escalate_in(acceptance, outcome.merge_sha)
    assert _node(acceptance.database, OWN_NODE)["state"] == "running"

    rework_head = "2" * 40
    rework = _rework_manifest(
        _next_event_id(acceptance),
        issue_id="ENG-9",
        branch="feature/eng-9",
        candidate_sha=rework_head,
    )
    stored = acceptance.window.stored_failure("demo")
    authorized = acceptance.ci_outbox.authorized_rework("demo", rework, stored)
    assert acceptance.window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=stored.reviewed_sha,
        rework=rework,
        correction_id=authorized,
    )
    _hand_lease_to_sol(acceptance, "ENG-9", rework_head)
    successor = await acceptance.submit("ENG-9", sha=rework_head, pr_number=17)

    assert successor.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE
    assert _node(acceptance.database, OWN_NODE)["state"] == "done"


@pytest.mark.asyncio
async def test_a_review_merged_node_stays_done(acceptance: Any) -> None:
    """Its Done is the old review's merge proof; reopened, the rework's
    Done write could never settle it again."""

    outcome = await _merged_then_failed(acceptance)
    _own_node(acceptance)
    bind_node(
        acceptance.database,
        node_id=OWN_NODE,
        execution_node="issue:ENG-9",
        completion={
            "kind": "review_merged",
            "review_id": outcome.review_id,
            "reviewed_sha": GOOD,
        },
        expected_revision=0,
        now=NOW,
    )
    _store(acceptance).set_state(OWN_NODE, "done")

    _escalate_in(acceptance, outcome.merge_sha)

    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    assert _node(acceptance.database, OWN_NODE)["state"] == "done"


@pytest.mark.asyncio
async def test_a_verification_receipt_node_stays_done(acceptance: Any) -> None:
    outcome = await _merged_then_failed(acceptance)
    _own_node(acceptance)
    with acceptance.database.transaction() as connection:
        bind_node_in(
            connection,
            node_id=OWN_NODE,
            execution_node="verification:gate",
            completion={
                "kind": "verification_receipt",
                "gate_id": "gate",
                "tree_hash": "a" * 40,
                "candidate_sha": "b" * 40,
                "dirty_patch_hash": "",
                "dependency_hash": "c" * 64,
                "runner_fingerprint": "runner-fp",
                "command": "pytest -q",
            },
            expected_revision=0,
            now=NOW,
        )
    _store(acceptance).set_state(OWN_NODE, "done")

    _escalate_in(acceptance, outcome.merge_sha)

    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    assert _node(acceptance.database, OWN_NODE)["state"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prior",
    [IssueState.POST_MERGE_ACCEPTANCE, IssueState.QA, IssueState.REVIEW],
)
async def test_an_escalation_from_a_non_done_state_reopens_nothing(
    acceptance: Any, prior: IssueState
) -> None:
    outcome = await _merged_then_failed(
        acceptance, before_merge=lambda: _own_node(acceptance)
    )
    acceptance.queue.transition(
        "ENG-9", prior, actor="operator", reason="held after merge"
    )
    # Leaving Done reopened the node; a node found done here is left.
    _store(acceptance).set_state(OWN_NODE, "done")

    _escalate_in(acceptance, outcome.merge_sha)

    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    assert _node(acceptance.database, OWN_NODE)["state"] == "done"


# --- a same-scope return from Done ---------------------------------------


def test_a_same_scope_return_from_done_reopens_the_issue_node(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.integration.test_fable_ready_acceptance import SHA_A
    from tests.test_graph_same_scope import ISSUE, NODE_ID, PROJECT
    from tests.test_work_graph_return_scope_cli import (
        _argv,
        _build_flow,
        _patch_flow,
        _patch_observe,
        _transfer_to_sol,
        _write_evidence,
    )
    from tests.test_work_graph_return_scope_cli import invoke as invoke_cli

    built = _build_flow(tmp_path)
    try:
        db = built.flow.database
        assert built.flow.queue.get(ISSUE).state is IssueState.DONE
        own = "roadmap:eng-9-own"
        WorkGraphStore(db, events=built.flow.events, now=lambda: NOW).upsert_node(
            node_id=own,
            project_key=PROJECT,
            title="ENG-9 own node",
            issue_id=ISSUE,
            state="done",
        )
        generation = _transfer_to_sol(built)
        _patch_flow(monkeypatch, built)
        _patch_observe(monkeypatch, SHA_A, True)

        result = invoke_cli(
            _argv(
                configured_repo,
                built,
                _write_evidence(tmp_path),
                writer_generation=generation,
                idempotency_key="cli-return-500",
            )
        )

        assert result.exit_code == 0, result.output
        assert built.flow.queue.get(ISSUE).state is IssueState.IN_DEVELOPMENT
        assert _node(db, own)["state"] == "running"
        assert _node(db, NODE_ID)["state"] == "blocked"
    finally:
        built.flow.close()
