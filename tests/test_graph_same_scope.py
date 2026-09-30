"""INFRA-335: tests for ``hermes_orchestrator.graph_same_scope``.

Exercises :func:`return_same_scope_in` against the real production-shaped
flow (:class:`~tests.integration.test_fable_ready_acceptance.
ProductionShapedFlow`) with a REAL ``WorktreeLeases`` port wired onto
``ReviewService.lease_transfer`` -- the exact OLD-3150 live shape: a
merged review, Sol still holding the writer lease at the reviewed
candidate, a roadmap verification node, and deliberately NO CI repair
wake. ``observe_worktree`` is injected rather than touching a real git
checkout.

Every refusal test dumps every durable table before and after the call
and asserts byte-identical results -- ``SameScopeRefused`` (or any
propagated exception) must never leave a partial write.

Scope note: this pass covers the ``SolAuthority`` service-level path
only (happy path, replay + conflict, wrong thread/generation, evidence
sha mismatch, head mismatch, dirty tree, node missing/done/unauthorized/
optional/bound-elsewhere, wrong lease id, wrong writer generation, and
atomic rollback when ``transfer_writer_in`` raises). The
``OperatorAuthority`` path is deliberately not covered here -- it is
being reworked.

INFRA-343: this pass also covers the fresh-return Builder assignment
and claim composition -- the published assignment's identity (fresh
epoch, managed package, exact lease, exact claim, provenance), the
active development claim, that prior superseded assignments stay
superseded, that the node NEVER ends the return still linked to the
issue, and the zero-write refusals when the managed seat binding
cannot resolve one.

Sol correction d9084029 (packet 1): the node CAS also unlinks a node
that was ALREADY bound to this same issue before the return (e.g. a
legacy link) -- not only a node that began unbound -- and completing
that formerly-linked node afterwards must never terminate the issue's
own execution identity; a node bound to a DIFFERENT issue still
refuses with zero writes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput
from hermes_orchestrator.graph_same_scope import (
    RETURN_EVENT,
    SameScopeRefused,
    SolAuthority,
    request_fingerprint,
    return_same_scope_in,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.project_work_graph import WorkGraphStore
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.integration.test_fable_ready_acceptance import (
    NOW,
    SHA_A,
    ProductionShapedFlow,
    merge_sha_for,
)
from tests.test_issue_targeting import (
    CELL_ID,
    OTHER_SESSION_ID,
    PACKAGE,
    SESSION_ID,
    _seed_binding,
    _seed_cell,
)

PROJECT = "demo"
ISSUE = "ENG-9"
NODE_ID = "roadmap:old-3150"
SHA_B = "b2" * 20

EVIDENCE_TEXT = "production-shape defect: fee evidence drops silently\n"
EVIDENCE_SHA256 = hashlib.sha256(EVIDENCE_TEXT.encode("utf-8")).hexdigest()
REQUIRED_TESTS = ("tests/test_fee_evidence.py::test_retained",)

TABLES = (
    "reviews",
    "lead_corrections",
    "worktree_leases",
    "work_nodes",
    "admitted_issues",
    "external_effects",
    "ci_repair_wakes",
    "ci_merge_ledger",
    "lead_assignments",
    "work_claims",
)


def _build_flow(
    tmp_path: Any,
    *,
    name: str = "flow",
    seed_cell: bool = True,
    cell_session_id: str = SESSION_ID,
    binding_session_id: str | None = None,
    package_hash: str | None = PACKAGE,
) -> SimpleNamespace:
    """The OLD-3150 live shape, minus the graph-return itself: a merged
    ENG-9 review, a real ``WorktreeLeases`` port wired onto
    ``reviews.lease_transfer`` with one fresh (writer=fable) lease, the
    ready Sol reviewer-channel identity, one unbound roadmap node, and
    (unless ``seed_cell`` is False) the project's one live development
    cell with its package-bound worker generation -- the managed seat
    binding :func:`~hermes_orchestrator.graph_same_scope.
    return_same_scope_in` composes its Builder assignment from
    (INFRA-343). ``binding_session_id`` (default: same as
    ``cell_session_id``) lets a test seed a STALE worker binding that
    names a different session than the cell's own current one.
    ``package_hash=None`` seeds a worker binding with no package bound
    at all."""

    flow_root = tmp_path / name
    flow_root.mkdir()
    flow = ProductionShapedFlow(flow_root)
    asyncio.run(flow.merger.ensure_thread(PROJECT))
    branch = flow.stage(ISSUE, SHA_A, pr_number=14)
    emitted = asyncio.run(
        flow.emitter.emit(PROJECT, ISSUE, verification=(("t", "ok"),))
    )
    outcome = asyncio.run(
        flow.submit(
            ISSUE, emitted.event.event_id, SHA_A, flow.verdict(SHA_A, branch, 14)
        )
    )
    assert outcome.kind == "merged"
    review_id = str(outcome.review_id)
    merge_sha = merge_sha_for(SHA_A)

    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id=ISSUE,
            repo_path=str(flow_root),
            path=str(flow_root / "lane-eng-9"),
            branch=branch,
            remote="origin",
        )
    )

    channel = flow.database.execute(
        "SELECT thread_id, generation FROM reviewer_channels "
        "WHERE project_key = ? AND state = 'ready'",
        (PROJECT,),
    ).fetchone()
    assert channel is not None
    thread_id = str(channel["thread_id"])
    generation = int(channel["generation"])

    graph = WorkGraphStore(flow.database, events=flow.events, now=lambda: NOW)
    node = graph.upsert_node(
        node_id=NODE_ID,
        project_key=PROJECT,
        title="OLD-3150 roadmap verification",
        issue_id=None,
        authorized=True,
        optional=False,
        state="blocked",
    )

    if seed_cell:
        _seed_cell(
            flow.database,
            cell_id=CELL_ID,
            project_key=PROJECT,
            session_id=cell_session_id,
        )
        _seed_binding(
            flow.database,
            cell_id=CELL_ID,
            session_id=(
                binding_session_id
                if binding_session_id is not None
                else cell_session_id
            ),
            package_hash=package_hash,
        )

    assignments = LeadAssignments(flow.database, events=flow.events, now=lambda: NOW)
    claims = WorkClaims(flow.database, events=flow.events, now=lambda: NOW)

    return SimpleNamespace(
        flow=flow,
        review_id=review_id,
        merge_sha=merge_sha,
        branch=branch,
        leases=leases,
        lease_id=lease.lease_id,
        thread_id=thread_id,
        generation=generation,
        node_id=node.node_id,
        assignments=assignments,
        claims=claims,
        cell_id=CELL_ID,
        session_id=cell_session_id,
        package_hash=package_hash,
    )


def _transfer_to_sol(built: SimpleNamespace, *, candidate_sha: str = SHA_A) -> int:
    """Fable -> sol hand-over -- the shape a candidate submission leaves
    behind. Returns the writer_generation afterwards."""

    updated = built.leases.transfer_writer(
        built.lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref=f"{built.thread_id}:{built.generation}",
        observed_head=candidate_sha,
        tree_clean=True,
        submitted_candidate_sha=candidate_sha,
    )
    return updated.writer_generation


def _dump(flow: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for table in TABLES:
        out[table] = [
            tuple(row)
            for row in flow.database.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        ]
    out["events"] = int(flow.database.scalar("SELECT count(*) FROM events"))
    return out


def _call(
    built: SimpleNamespace,
    *,
    writer_generation: int,
    authority: Any = None,
    idempotency_key: str = "same-scope-old-3150",
    review_id: str | None = None,
    lease_id: str | None = None,
    node_id: str | None = None,
    evidence_path: str = "evidence/old-3150.txt",
    evidence_text: str = EVIDENCE_TEXT,
    evidence_sha256: str = EVIDENCE_SHA256,
    reason: str = "production-shape defect found by roadmap verification",
    correction: str = "add regression coverage for the fee-evidence drop",
    required_tests: tuple[str, ...] = REQUIRED_TESTS,
    observe_worktree: Any = None,
    connection: Any = None,
) -> dict[str, Any]:
    if authority is None:
        authority = SolAuthority(thread_id=built.thread_id, generation=built.generation)
    if observe_worktree is None:

        def observe_worktree(_path: Any) -> tuple[str, bool]:
            return SHA_A, True

    kwargs = dict(
        reviews=built.flow.reviews,
        assignments=built.assignments,
        claims=built.claims,
        project_key=PROJECT,
        issue_id=ISSUE,
        node_id=node_id or built.node_id,
        review_id=review_id or built.review_id,
        lease_id=lease_id or built.lease_id,
        writer_generation=writer_generation,
        authority=authority,
        evidence_path=evidence_path,
        evidence_text=evidence_text,
        evidence_sha256=evidence_sha256,
        reason=reason,
        correction=correction,
        required_tests=required_tests,
        idempotency_key=idempotency_key,
        observe_worktree=observe_worktree,
    )
    if connection is not None:
        return return_same_scope_in(connection, **kwargs)
    with built.flow.database.transaction() as conn:
        return return_same_scope_in(conn, **kwargs)


def _assert_refused(
    built: SimpleNamespace, *, match: str | None = None, **overrides: Any
) -> None:
    before = _dump(built.flow)
    with pytest.raises(SameScopeRefused, match=match):
        _call(built, **overrides)
    assert _dump(built.flow) == before


# --- 1. happy path -----------------------------------------------------


def test_happy_path_atomic_return(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    before = _dump(built.flow)

    result = _call(built, writer_generation=generation)

    assert result["replayed"] is False
    correction_id = result["correction_id"]
    assert result["issue_state"] == IssueState.IN_DEVELOPMENT.value
    assert result["review_state"] == "qa_rejected"
    assert result["node_state"] == "blocked"
    assert result["reviewed_sha"] == SHA_A
    assert result["merge_sha"] == built.merge_sha
    assert result["writer_generation_after"] == generation + 1

    review_row = built.flow.database.execute(
        "SELECT state, reason FROM reviews WHERE review_id = ?", (built.review_id,)
    ).fetchone()
    assert review_row["state"] == "qa_rejected"
    assert review_row["reason"].startswith("graph_same_scope: ")

    actor = f"sol:{built.thread_id}:{built.generation}"
    events = built.flow.database.execute(
        "SELECT event_type, actor FROM events WHERE aggregate_type = 'review' "
        "AND aggregate_id = ? ORDER BY sequence",
        (built.review_id,),
    ).fetchall()
    event_pairs = [(row["event_type"], row["actor"]) for row in events]
    assert ("review.scope_returned", actor) in event_pairs
    assert ("review.qa_rejected", actor) in event_pairs

    assert built.flow.queue.get(ISSUE).state is IssueState.IN_DEVELOPMENT

    effect_id = f"linear:{ISSUE}:qa-rejected:{built.review_id}"
    effect_row = built.flow.database.execute(
        "SELECT state FROM external_effects WHERE effect_id = ?", (effect_id,)
    ).fetchone()
    assert effect_row is not None and effect_row["state"] == "pending"

    correction_row = built.flow.database.execute(
        "SELECT source, state, packets_json FROM lead_corrections "
        "WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    assert correction_row["source"] == "graph_same_scope"
    assert correction_row["state"] == "pending"
    packets = json.loads(correction_row["packets_json"])
    assert len(packets) == 1
    packet = packets[0]
    assert tuple(packet["required_tests"]) == REQUIRED_TESTS
    assert built.node_id in packet["evidence"]
    assert "evidence/old-3150.txt" in packet["evidence"]
    assert EVIDENCE_SHA256 in packet["evidence"]

    lease_row = built.flow.database.execute(
        "SELECT writer_role, writer_generation, submitted_candidate_sha "
        "FROM worktree_leases WHERE lease_id = ?",
        (built.lease_id,),
    ).fetchone()
    assert lease_row["writer_role"] == "fable"
    assert lease_row["writer_generation"] == generation + 1
    assert lease_row["submitted_candidate_sha"] is None

    node_row = built.flow.database.execute(
        "SELECT issue_id, state, parked_reason FROM work_nodes WHERE node_id = ?",
        (built.node_id,),
    ).fetchone()
    # INFRA-343 part B: the node is parked but NEVER linked to the issue
    # -- a terminal unbound node linked to the issue is exactly what
    # made ``project_work_graph.issue_execution_active`` treat this
    # issue's own execution as over once the node itself completed.
    assert node_row["issue_id"] is None
    assert node_row["state"] == "blocked"
    assert correction_id in node_row["parked_reason"]

    # INFRA-343 part A: the Builder's fresh, package-bearing assignment
    # and its active development claim, composed on the SAME connection.
    assert result["cell_id"] == built.cell_id
    assert result["session_id"] == built.session_id
    assert result["package_hash"] == PACKAGE
    assignment_row = built.flow.database.execute(
        "SELECT * FROM lead_assignments WHERE assignment_id = ?",
        (result["assignment_id"],),
    ).fetchone()
    assert assignment_row is not None
    assert assignment_row["state"] == "published"
    assert assignment_row["issue_id"] == ISSUE
    assert assignment_row["cell_id"] == built.cell_id
    assert assignment_row["session_id"] == built.session_id
    assert assignment_row["package_hash"] == PACKAGE
    assert assignment_row["worktree_lease_id"] == built.lease_id
    assert assignment_row["seat_generation"] == 1
    assert assignment_row["work_claim_id"] == result["claim_id"]
    assert assignment_row["instruction_provenance"] == "graph_same_scope"
    assert assignment_row["queue_transition"] == "in_development->in_development"
    assert assignment_row["instruction_id"] == f"graph-same-scope:{correction_id}"
    assert assignment_row["instruction_body"] is not None
    for test in REQUIRED_TESTS:
        assert test in assignment_row["instruction_body"]

    claim_row = built.flow.database.execute(
        "SELECT * FROM work_claims WHERE claim_id = ?", (result["claim_id"],)
    ).fetchone()
    assert claim_row is not None
    assert claim_row["state"] == "active"
    assert claim_row["issue_id"] == ISSUE
    assert claim_row["cell_id"] == built.cell_id
    assert claim_row["role"] == "development"

    return_event = built.flow.database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'work_graph.scope_returned' AND aggregate_id = ?",
        ("same-scope-old-3150",),
    ).fetchone()
    assert return_event is not None
    payload = json.loads(return_event["payload_json"])
    assert payload["correction_id"] == correction_id
    assert payload["replayed"] is False
    assert payload["assignment_id"] == result["assignment_id"]
    assert payload["claim_id"] == result["claim_id"]
    assert (
        isinstance(payload.get("request_fingerprint"), str)
        and payload["request_fingerprint"]
    )

    after = _dump(built.flow)
    assert after["ci_repair_wakes"] == before["ci_repair_wakes"]
    assert after["ci_merge_ledger"] == before["ci_merge_ledger"]


def test_happy_path_supersedes_prior_live_assignment(tmp_path: Any) -> None:
    """A prior live (``published``) assignment for this exact (issue,
    session) is CASed to ``superseded`` -- never revived -- and the
    fresh epoch is a brand new row; an assignment that was ALREADY
    superseded before the call (the OLD-3150 shape: both prior
    assignments already superseded) is left byte-for-byte untouched."""

    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)

    with built.flow.database.transaction() as connection:
        already_superseded = built.assignments.publish_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            cell_id=built.cell_id,
            session_id=built.session_id,
            profile_alias="max-c",
            instruction_id="prior-instruction-1",
            queue_transition="queued->in_development",
        )
        assert already_superseded is not None
        assert built.assignments.supersede_published_in(
            connection,
            already_superseded.assignment_id,
            session_id=built.session_id,
            reason="test setup: an earlier consumed epoch",
        )
        still_live = built.assignments.publish_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            cell_id=built.cell_id,
            session_id=built.session_id,
            profile_alias="max-c",
            instruction_id="prior-instruction-2",
            queue_transition="queued->in_development",
        )
        assert still_live is not None
        assert still_live.state == "published"

    result = _call(built, writer_generation=generation)

    already_superseded_row = built.flow.database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = ?",
        (already_superseded.assignment_id,),
    ).fetchone()
    assert already_superseded_row["state"] == "superseded"

    still_live_row = built.flow.database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = ?",
        (still_live.assignment_id,),
    ).fetchone()
    assert still_live_row["state"] == "superseded"

    fresh_row = built.flow.database.execute(
        "SELECT state, package_hash FROM lead_assignments WHERE assignment_id = ?",
        (result["assignment_id"],),
    ).fetchone()
    assert fresh_row["state"] == "published"
    assert fresh_row["package_hash"] == PACKAGE
    assert result["assignment_id"] not in (
        already_superseded.assignment_id,
        still_live.assignment_id,
    )


def test_returned_node_going_done_never_terminates_issue_execution(
    tmp_path: Any,
) -> None:
    """INFRA-343 part B, read-only regression: the OLD-3150 failure was
    that ``project_work_graph.issue_execution_active`` read a terminal,
    UNBOUND roadmap node linked to the issue as terminating the whole
    issue's own execution once that node completed. Since the return no
    longer links the node to the issue at all, driving the node all the
    way to ``done`` afterwards must not flip the issue's execution
    identity to inactive."""

    from hermes_orchestrator.project_work_graph import issue_execution_active

    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _call(built, writer_generation=generation)

    node_row = built.flow.database.execute(
        "SELECT issue_id FROM work_nodes WHERE node_id = ?", (built.node_id,)
    ).fetchone()
    assert node_row["issue_id"] is None

    with built.flow.database.transaction() as connection:
        connection.execute(
            "UPDATE work_nodes SET state = 'done' WHERE node_id = ?",
            (built.node_id,),
        )

    identity = issue_execution_active(
        built.flow.database, project_key=PROJECT, issue_id=ISSUE
    )
    assert identity.active is True


def test_already_linked_node_is_unlinked_by_successful_return(tmp_path: Any) -> None:
    """Packet 1 (Sol correction d9084029): a node that already carries
    ``issue_id`` for the exact issue being returned (e.g. linked before
    INFRA-343 landed, or by any other legacy path) must come out of a
    successful return unbound too -- the CAS clears ``issue_id`` to
    NULL in the same all-or-nothing park transaction, exactly as it
    does for a node that began unbound."""

    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    graph = WorkGraphStore(
        built.flow.database, events=built.flow.events, now=lambda: NOW
    )
    graph.upsert_node(
        node_id="roadmap:already-linked",
        project_key=PROJECT,
        title="already linked to the returned issue",
        issue_id=ISSUE,
        authorized=True,
        optional=False,
        state="blocked",
    )

    result = _call(
        built, writer_generation=generation, node_id="roadmap:already-linked"
    )
    assert result["replayed"] is False

    node_row = built.flow.database.execute(
        "SELECT issue_id, state, parked_reason FROM work_nodes WHERE node_id = ?",
        ("roadmap:already-linked",),
    ).fetchone()
    assert node_row["issue_id"] is None
    assert node_row["state"] == "blocked"
    assert result["correction_id"] in node_row["parked_reason"]


def test_completing_formerly_linked_node_never_terminates_issue_execution(
    tmp_path: Any,
) -> None:
    """Packet 1 regression, the exact evidence shape from Sol's
    correction: pre-link a verification node to the issue being
    returned, return it successfully, then complete the node. Because
    the return's CAS already cleared the node's ``issue_id``, the
    issue's execution identity must stay active -- never ``node_terminal``."""

    from hermes_orchestrator.project_work_graph import issue_execution_active

    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    graph = WorkGraphStore(
        built.flow.database, events=built.flow.events, now=lambda: NOW
    )
    graph.upsert_node(
        node_id="roadmap:already-linked-2",
        project_key=PROJECT,
        title="already linked to the returned issue",
        issue_id=ISSUE,
        authorized=True,
        optional=False,
        state="blocked",
    )

    _call(built, writer_generation=generation, node_id="roadmap:already-linked-2")

    with built.flow.database.transaction() as connection:
        connection.execute(
            "UPDATE work_nodes SET state = 'done' WHERE node_id = ?",
            ("roadmap:already-linked-2",),
        )

    identity = issue_execution_active(
        built.flow.database, project_key=PROJECT, issue_id=ISSUE
    )
    assert identity.active is True


# --- 2. idempotent replay + conflict --------------------------------------


def test_idempotent_replay_zero_writes_then_conflicting_reason_refused(
    tmp_path: Any,
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)

    result = _call(built, writer_generation=generation)
    after_first = _dump(built.flow)

    replay = _call(built, writer_generation=generation)
    assert replay["replayed"] is True
    assert replay["correction_id"] == result["correction_id"]
    assert _dump(built.flow) == after_first

    with pytest.raises(SameScopeRefused, match="same-scope-old-3150"):
        _call(
            built, writer_generation=generation, reason="a completely different reason"
        )
    assert _dump(built.flow) == after_first


def test_legacy_scope_returned_replay_stays_orphaned_zero_write(
    tmp_path: Any,
) -> None:
    """Packet 2 (Sol correction d9084029), the exact live PR2/OLD-3150
    evidence shape: a ``work_graph.scope_returned`` event already exists
    under this idempotency key from BEFORE INFRA-343 landed, so its
    durable payload carries no ``assignment_id``/``claim_id`` (the
    pre-INFRA-343 return never composed a Builder assignment or claim).
    Replaying ``return_same_scope_in`` with the identical request only
    ever returns that same stored legacy payload -- it is a genuine
    zero-write replay, and it must NOT be mistaken for a repair: the
    replayed result still lacks ``assignment_id``/``claim_id`` and
    still carries no active implementer. The real repair is
    ``target-issue`` / ``issue_targeting.compose_issue_target`` (see
    ``tests/test_issue_targeting.py``), never rerunning this command."""

    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)

    authority = SolAuthority(thread_id=built.thread_id, generation=built.generation)
    idempotency_key = "same-scope-old-3150"
    request = {
        "project_key": PROJECT,
        "issue_id": ISSUE,
        "node_id": built.node_id,
        "review_id": built.review_id,
        "lease_id": built.lease_id,
        "writer_generation": generation,
        "authority": asdict(authority),
        "evidence_path": "evidence/old-3150.txt",
        "evidence_sha256": EVIDENCE_SHA256.lower(),
        "reason": "production-shape defect found by roadmap verification",
        "correction": "add regression coverage for the fee-evidence drop",
        "required_tests": list(REQUIRED_TESTS),
    }
    fingerprint = request_fingerprint(request)
    legacy_result = {
        **request,
        "request_fingerprint": fingerprint,
        "correction_id": "legacy-correction-pre-infra-343",
        "reviewed_sha": SHA_A,
        "merge_sha": built.merge_sha,
        "writer_generation_after": generation + 1,
        "issue_state": IssueState.IN_DEVELOPMENT.value,
        "review_state": "qa_rejected",
        "node_state": "blocked",
        "replayed": False,
        # Deliberately no assignment_id/claim_id/cell_id/session_id/
        # package_hash -- the pre-INFRA-343 shape.
    }
    with built.flow.database.transaction() as connection:
        built.flow.events.append(
            connection,
            EventInput(
                event_type=RETURN_EVENT,
                aggregate_type="work_node",
                aggregate_id=idempotency_key,
                actor=authority.actor,
                payload=legacy_result,
            ),
        )

    before = _dump(built.flow)
    replay = _call(
        built,
        writer_generation=generation,
        idempotency_key=idempotency_key,
    )

    assert replay["replayed"] is True
    assert "assignment_id" not in replay
    assert "claim_id" not in replay
    assert _dump(built.flow) == before


# --- 3. zero-write refusals -----------------------------------------------


def test_refuses_wrong_thread(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _assert_refused(
        built,
        writer_generation=generation,
        authority=SolAuthority(thread_id="thr_wrong", generation=built.generation),
        match="not the current ready Sol owner",
    )


def test_refuses_wrong_generation(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _assert_refused(
        built,
        writer_generation=generation,
        authority=SolAuthority(
            thread_id=built.thread_id, generation=built.generation + 1
        ),
        match="not the current ready Sol owner",
    )


def test_refuses_evidence_sha_mismatch(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _assert_refused(
        built,
        writer_generation=generation,
        evidence_sha256="0" * 64,
        match="does not match the declared sha256",
    )


def test_refuses_worktree_head_mismatch(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _assert_refused(
        built,
        writer_generation=generation,
        observe_worktree=lambda _path: (SHA_B, True),
        match="not the reviewed",
    )


def test_refuses_dirty_worktree(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _assert_refused(
        built,
        writer_generation=generation,
        observe_worktree=lambda _path: (SHA_A, False),
        match="not clean",
    )


def test_refuses_missing_node(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _assert_refused(
        built,
        writer_generation=generation,
        node_id="roadmap:does-not-exist",
        match="is not in project",
    )


def test_refuses_node_state_done(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    graph = WorkGraphStore(
        built.flow.database, events=built.flow.events, now=lambda: NOW
    )
    graph.upsert_node(
        node_id="roadmap:already-done",
        project_key=PROJECT,
        title="already done",
        issue_id=None,
        authorized=True,
        optional=False,
        state="done",
    )
    _assert_refused(
        built,
        writer_generation=generation,
        node_id="roadmap:already-done",
        match="is terminal",
    )


def test_refuses_node_unauthorized(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    graph = WorkGraphStore(
        built.flow.database, events=built.flow.events, now=lambda: NOW
    )
    graph.upsert_node(
        node_id="roadmap:unauthorized",
        project_key=PROJECT,
        title="unauthorized",
        issue_id=None,
        authorized=False,
        optional=False,
        state="blocked",
    )
    _assert_refused(
        built,
        writer_generation=generation,
        node_id="roadmap:unauthorized",
        match="is not authorized",
    )


def test_refuses_node_optional(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    graph = WorkGraphStore(
        built.flow.database, events=built.flow.events, now=lambda: NOW
    )
    graph.upsert_node(
        node_id="roadmap:optional-scope",
        project_key=PROJECT,
        title="optional",
        issue_id=None,
        authorized=True,
        optional=True,
        state="blocked",
    )
    _assert_refused(
        built,
        writer_generation=generation,
        node_id="roadmap:optional-scope",
        match="is optional scope",
    )


def test_refuses_node_bound_to_another_issue(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    graph = WorkGraphStore(
        built.flow.database, events=built.flow.events, now=lambda: NOW
    )
    graph.upsert_node(
        node_id="roadmap:bound-elsewhere",
        project_key=PROJECT,
        title="bound elsewhere",
        issue_id="ENG-77",
        authorized=True,
        optional=False,
        state="blocked",
    )
    _assert_refused(
        built,
        writer_generation=generation,
        node_id="roadmap:bound-elsewhere",
        match="is bound to issue",
    )


def test_refuses_wrong_lease_id(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _assert_refused(
        built,
        writer_generation=generation,
        lease_id="lease-does-not-exist",
        match="not.*lease-does-not-exist",
    )


def test_refuses_wrong_writer_generation(tmp_path: Any) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _assert_refused(
        built,
        writer_generation=generation + 5,
        match="not the current ready Sol owner|writer generation",
    )


# --- INFRA-343: the Builder assignment/claim composition, zero-write ------


def test_refuses_no_live_development_cell(tmp_path: Any) -> None:
    """No ``project_cells`` row at all for the project: the whole
    transaction -- including the queue transition, correction, and
    lease transfer already staged before this predicate runs -- rolls
    back with zero writes."""

    built = _build_flow(tmp_path, seed_cell=False)
    generation = _transfer_to_sol(built)
    _assert_refused(
        built,
        writer_generation=generation,
        match="live development cell",
    )


def test_refuses_no_bound_package(tmp_path: Any) -> None:
    """The cell exists and is live, but its active worker generation has
    no immutable package snapshot bound to it -- a package-less
    same-scope return is never published."""

    built = _build_flow(tmp_path, package_hash=None)
    generation = _transfer_to_sol(built)
    _assert_refused(
        built,
        writer_generation=generation,
        match="no immutable role package bound",
    )


def test_refuses_stale_binding_names_another_session(tmp_path: Any) -> None:
    """The cell's active worker binding names a DIFFERENT session than
    the cell's own current session -- a stale binding is never trusted
    for identity."""

    built = _build_flow(
        tmp_path,
        cell_session_id=SESSION_ID,
        binding_session_id=OTHER_SESSION_ID,
    )
    generation = _transfer_to_sol(built)
    _assert_refused(
        built,
        writer_generation=generation,
        match="stale binding",
    )


# --- 4. crash/atomicity ---------------------------------------------------


def test_lease_transfer_crash_rolls_back_the_whole_transaction(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    before = _dump(built.flow)

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("simulated crash in transfer_writer_in")

    monkeypatch.setattr(built.leases, "transfer_writer_in", boom)

    with pytest.raises(RuntimeError, match="simulated crash"):
        _call(built, writer_generation=generation)

    assert _dump(built.flow) == before


def test_publish_in_crash_rolls_back_review_queue_lease_and_correction(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-343: a failure composing the Builder's assignment (after
    the review CAS, correction delivery, queue transition, and writer
    lease transfer already staged) unwinds every one of those writes
    too -- one transaction, all or nothing."""

    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    before = _dump(built.flow)

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("simulated crash in publish_in")

    monkeypatch.setattr(built.assignments, "publish_in", boom)

    with pytest.raises(RuntimeError, match="simulated crash"):
        _call(built, writer_generation=generation)

    assert _dump(built.flow) == before
    # The lease must still show Sol as writer -- the transfer rolled
    # back along with everything else.
    lease_row = built.flow.database.execute(
        "SELECT writer_role FROM worktree_leases WHERE lease_id = ?",
        (built.lease_id,),
    ).fetchone()
    assert lease_row["writer_role"] == "sol"


# --- adversarial: operator decisions never authorize a return ---------------


def _record_approved_decision(built: SimpleNamespace, decision_id: str) -> None:
    """An ``approved`` operator decision for THIS project and issue whose
    choice literally names a return-scope -- the widest plausible
    authority an optional operator mode would have accepted."""

    with built.flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO operator_decisions(decision_id, issue_id, project_key, "
            "cell_id, session_id, actor, choice, status, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                decision_id,
                ISSUE,
                PROJECT,
                "cell-1",
                "session-1",
                "operator",
                "return-scope: return the merged scope to the Builder",
                "approved",
                "2026-09-14T00:00:00+00:00",
            ),
        )


def test_an_approved_operator_decision_authorizes_nothing(tmp_path: Any) -> None:
    """Coordinator note 3e7d0095 on INFRA-335: there is no optional
    operator authority. Even an ``approved`` decision bound to this exact
    project and issue, offered as the authority object, is refused with
    zero writes; only the exact ready Sol owner may return graph scope."""

    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _record_approved_decision(built, "decision-return-scope")
    # 1. A decision-shaped authority object (what an operator mode would
    #    have constructed) is refused before any predicate is consulted.
    _assert_refused(
        built,
        writer_generation=generation,
        authority=SimpleNamespace(
            decision_id="decision-return-scope",
            actor="operator:decision-return-scope",
        ),
        match="only the exact current ready Sol owner",
    )
    # 2. The recorded approval does not soften the Sol-owner predicate.
    _assert_refused(
        built,
        writer_generation=generation,
        authority=SolAuthority(thread_id="thr_operator", generation=built.generation),
        match="not the current ready Sol owner",
    )
    # 3. Nor the exact-writer predicate.
    _assert_refused(
        built,
        writer_generation=generation,
        authority=SolAuthority(
            thread_id=built.thread_id, generation=built.generation + 1
        ),
        match="not the current ready Sol owner",
    )
    # 4. The exact Sol owner still succeeds and the audit trail names Sol.
    result = _call(built, writer_generation=generation, idempotency_key="sol-return")
    assert result["replayed"] is False
    actors = {
        str(row["actor"])
        for row in built.flow.database.execute(
            "SELECT actor FROM events WHERE event_type IN "
            "('review.qa_rejected', 'review.scope_returned', "
            "'work_graph.scope_returned')"
        ).fetchall()
    }
    assert actors == {f"sol:{built.thread_id}:{built.generation}"}


def test_second_return_of_the_same_review_refuses_after_commit(tmp_path: Any) -> None:
    """One return, ever, per merged review: a second caller under a
    different idempotency key refuses on the review CAS with zero writes."""

    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _call(built, writer_generation=generation, idempotency_key="first")
    _assert_refused(
        built,
        writer_generation=generation,
        idempotency_key="second",
        match="not a merged review",
    )
