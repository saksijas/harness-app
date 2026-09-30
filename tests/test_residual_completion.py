"""Tests for the residual completion inventory and resolver (INFRA-274).

Every fixture seeds real durable rows through :meth:`Database.execute`
(mirroring ``tests/test_lane_intent.py``'s seeding style) and then
drives :func:`observe_residuals` for real, so each table's linkage and
terminal-state handling is exercised end-to-end. :func:`resolve_residual_disposition`
itself stays a pure function of an already-observed inventory, tested
separately against constructed :class:`ResidualInventory` values.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.graph_lifecycle import bind_node_in
from hermes_orchestrator.residual_completion import (
    DECIDER_REQUIRED,
    DISPOSITION_ACCEPTED,
    EVIDENCE_REQUIRED,
    FOLLOW_UP_REQUIRED,
    NO_RESIDUALS,
    UNDISPOSITIONED_RESIDUALS,
    NonterminalResidual,
    ResidualDecision,
    ResidualInventory,
    observe_residuals,
    resolve_residual_disposition,
)

PROJECT = "demo"
ISSUE = "INFRA-900"
CELL = "cell-1"
SESSION = "session-1"
NOW = "2026-08-01T00:00:00+00:00"
# A verification_receipt policy ``bind_node_in`` accepts (all eight keys).
VERIFICATION_POLICY = {
    "kind": "verification_receipt",
    "gate_id": "gate",
    "tree_hash": "a" * 40,
    "candidate_sha": "b" * 40,
    "dirty_patch_hash": "",
    "dependency_hash": "c" * 64,
    "runner_fingerprint": "runner-fp",
    "command": "pytest -q",
}


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


# --- durable-row seeding helpers --------------------------------------


def _seed_review(
    database: Database, *, review_id: str = "review-1", state: str = "approved"
) -> None:
    database.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at"
        ") VALUES (?, ?, ?, 'event-1', 'org/repo', 'branch-1', 1, "
        "'deadbeef', ?, NULL, NULL, NULL, ?, ?)",
        (review_id, PROJECT, ISSUE, state, NOW, NOW),
    )


def _seed_packet(
    database: Database,
    *,
    packet_id: str = "packet-1",
    state: str = "planned",
    issue_id: str = ISSUE,
    session_id: str = SESSION,
    cell_id: str = CELL,
    tool_use_id: str | None = None,
) -> None:
    database.execute(
        "INSERT INTO subagent_packets("
        "packet_id, issue_id, project_key, cell_id, session_id, generation, "
        "model_tier, effort, allowed_files_json, worktree, depends_on_json, "
        "red_test, verification_json, invariants, resource_note, state, "
        "tool_use_id, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, 1, 'sonnet', 'medium', '[]', '/tmp/wt', "
        "'[]', 'pytest -q', '[]', 'none', 'low', ?, ?, ?, ?)",
        (
            packet_id,
            issue_id,
            PROJECT,
            cell_id,
            session_id,
            state,
            tool_use_id,
            NOW,
            NOW,
        ),
    )


def _seed_child(
    database: Database,
    *,
    session_id: str = SESSION,
    child_id: str = "child-1",
    state: str = "started",
) -> None:
    database.execute(
        "INSERT INTO lead_children(session_id, child_id, state, started_at) "
        "VALUES (?, ?, ?, ?)",
        (session_id, child_id, state, NOW),
    )


def _seed_invocation(
    database: Database,
    *,
    session_id: str = SESSION,
    child_id: str,
    tool_use_id: str,
    source: str = "launch_result",
) -> None:
    """Seed one migration 0097 ``lead_child_invocations`` row -- the
    ONLY evidenced mapping between a ``lead_children.child_id``
    (lifecycle agent id) and a ``subagent_packets.tool_use_id``
    (invocation id); see Sol correction 8e5d1413. Real writers
    (``LeadChildTracker.bind_invocations`` /
    ``child_evidence.scan_invocation_bindings``) land with the sibling
    INFRA-322 producer slice -- seeded directly by SQL here meanwhile.
    """

    database.execute(
        "INSERT INTO lead_child_invocations("
        "session_id, child_id, tool_use_id, source, bound_at"
        ") VALUES (?, ?, ?, ?, ?)",
        (session_id, child_id, tool_use_id, source, NOW),
    )


def _seed_claim(
    database: Database,
    *,
    claim_id: str = "claim-1",
    cell_id: str = CELL,
    state: str = "active",
) -> None:
    database.execute(
        "INSERT INTO work_claims("
        "claim_id, project_key, issue_id, cell_id, role, child_lane, state, "
        "opened_at, updated_at"
        ") VALUES (?, ?, ?, ?, 'development', '', ?, ?, ?)",
        (claim_id, PROJECT, ISSUE, cell_id, state, NOW, NOW),
    )


def _seed_assignment(
    database: Database,
    *,
    assignment_id: str = "assignment-1",
    issue_id: str = ISSUE,
    cell_id: str = CELL,
    session_id: str = SESSION,
    state: str = "published",
) -> None:
    database.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, created_at, updated_at"
        ") VALUES (?, 1, ?, ?, ?, ?, 'max-a', 'instruction-1', "
        "'transition-1', ?, ?, ?)",
        (assignment_id, PROJECT, issue_id, cell_id, session_id, state, NOW, NOW),
    )


def _seed_work_node(
    database: Database,
    *,
    node_id: str = "node-1",
    state: str = "planned",
    own_node: bool = False,
) -> None:
    """Seed a work node carrying this issue's id.

    INFRA-454: a lone unbound node carrying the issue id is the issue's
    OWN node, which its Done write completes, so it is never a residual.
    By default this seeds the other shape, a node of the issue that is
    bound to a different executor (a verification gate) and is genuinely
    outstanding work. ``own_node=True`` seeds the lone unbound shape.
    """

    database.execute(
        "INSERT INTO work_nodes("
        "node_id, schema_version, project_key, kind, issue_id, title, "
        "state, created_at, updated_at"
        ") VALUES (?, 1, ?, 'roadmap', ?, 'do the thing', ?, ?, ?)",
        (node_id, PROJECT, ISSUE, state, NOW, NOW),
    )
    if own_node:
        return
    # Production-shaped: through ``bind_node_in``'s own validation, so the
    # executor is ``verification:<gate_id>`` and the policy carries all
    # eight keys a real verification binding must. Production binds a
    # node only while it is nonterminal ("terminal scope cannot be
    # rebound"), so a terminal node is bound as planned and then moved.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE work_nodes SET state='planned' WHERE node_id=?", (node_id,)
        )
        bind_node_in(
            connection,
            node_id=node_id,
            execution_node=f"verification:{VERIFICATION_POLICY['gate_id']}",
            completion=dict(VERIFICATION_POLICY),
            expected_revision=0,
            now=datetime.fromisoformat(NOW),
        )
        connection.execute(
            "UPDATE work_nodes SET state=? WHERE node_id=?", (state, node_id)
        )


def _seed_handoff(
    database: Database,
    *,
    handoff_id: str = "handoff-1",
    cell_id: str = CELL,
    state: str = "submitted",
) -> None:
    database.execute(
        "INSERT INTO handoffs("
        "handoff_id, cell_id, state, document_json, markdown, created_at, "
        "updated_at"
        ") VALUES (?, ?, ?, '{}', '# handoff', ?, ?)",
        (handoff_id, cell_id, state, NOW, NOW),
    )


def _inventory(residuals: tuple[NonterminalResidual, ...]) -> ResidualInventory:
    return ResidualInventory(
        project_key=PROJECT,
        issue_id=ISSUE,
        residuals=residuals,
        observed_at=NOW,
    )


BLOCKING_RESIDUAL = NonterminalResidual(
    kind="claim", identity="claim-1", state="active", blocking=True, revision="rev-1"
)


def _assert_revision(residual: NonterminalResidual) -> None:
    """Every observed residual carries a nonempty sha256 hex digest."""

    assert isinstance(residual.revision, str)
    assert len(residual.revision) == 64
    int(residual.revision, 16)  # raises ValueError if not hex


# --- acceptance 1: no residuals -> done --------------------------------


def test_no_residuals_is_clear_and_done(database: Database) -> None:
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert inventory.residuals == ()
    assert inventory.blocking == ()
    assert inventory.is_clear is True

    resolution = resolve_residual_disposition(inventory, None)
    assert resolution.result == "done"
    assert resolution.reason == NO_RESIDUALS
    assert resolution.decision is None


def test_clear_inventory_is_done_regardless_of_decision(database: Database) -> None:
    """Rule 1: a clear inventory is ``done`` even with a decision that
    would otherwise be rejected (empty ``decided_by`` here)."""

    inventory = _inventory(())
    decision = ResidualDecision(kind="same_scope", decided_by="", evidence={})
    resolution = resolve_residual_disposition(inventory, decision)
    assert resolution.result == "done"
    assert resolution.reason == NO_RESIDUALS


# --- acceptance 5: residuals + no decision -> scope_required -----------


def test_blocking_residuals_no_decision_is_scope_required(database: Database) -> None:
    _seed_claim(database)
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert inventory.is_clear is False

    resolution = resolve_residual_disposition(inventory, None)
    assert resolution.result == "scope_required"
    assert resolution.reason == UNDISPOSITIONED_RESIDUALS


def test_decider_required_for_empty_decided_by() -> None:
    inventory = _inventory((BLOCKING_RESIDUAL,))
    decision = ResidualDecision(kind="same_scope", decided_by="   ", evidence={})
    resolution = resolve_residual_disposition(inventory, decision)
    assert resolution.result == "scope_required"
    assert resolution.reason == DECIDER_REQUIRED


def test_follow_up_required_for_new_scope_without_issue() -> None:
    inventory = _inventory((BLOCKING_RESIDUAL,))
    decision = ResidualDecision(
        kind="new_scope", decided_by="operator-1", evidence={}
    )
    resolution = resolve_residual_disposition(inventory, decision)
    assert resolution.result == "scope_required"
    assert resolution.reason == FOLLOW_UP_REQUIRED


def test_evidence_required_for_obsolete_without_evidence() -> None:
    inventory = _inventory((BLOCKING_RESIDUAL,))
    decision = ResidualDecision(kind="obsolete", decided_by="operator-1", evidence={})
    resolution = resolve_residual_disposition(inventory, decision)
    assert resolution.result == "scope_required"
    assert resolution.reason == EVIDENCE_REQUIRED


# --- acceptance 8: planned packet does not block, reserved does -------


def test_planned_packet_alone_does_not_block(database: Database) -> None:
    _seed_packet(database, state="planned")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert len(inventory.residuals) == 1
    residual = inventory.residuals[0]
    assert residual.kind == "packet"
    assert residual.state == "planned"
    assert residual.blocking is False
    assert inventory.blocking == ()
    assert inventory.is_clear is True

    resolution = resolve_residual_disposition(inventory, None)
    assert resolution.result == "done"
    assert resolution.reason == NO_RESIDUALS


def test_reserved_packet_blocks(database: Database) -> None:
    _seed_packet(database, packet_id="packet-2", state="reserved")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert len(inventory.residuals) == 1
    residual = inventory.residuals[0]
    assert residual.kind == "packet"
    assert residual.identity == "packet-2"
    assert residual.state == "reserved"
    assert residual.blocking is True
    assert inventory.is_clear is False


def test_terminal_packet_states_are_omitted(database: Database) -> None:
    for index, state in enumerate(("failed", "rejected", "accepted")):
        _seed_packet(database, packet_id=f"packet-terminal-{index}", state=state)
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert inventory.residuals == ()


# --- one test per residual kind ----------------------------------------


def test_observes_review_residual(database: Database) -> None:
    _seed_review(database, review_id="review-1", state="corrections_required")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    reviews = [r for r in inventory.residuals if r.kind == "review"]
    assert len(reviews) == 1
    residual = reviews[0]
    assert residual.kind == "review"
    assert residual.identity == "review-1"
    assert residual.state == "corrections_required"
    assert residual.blocking is True
    _assert_revision(residual)


def test_terminal_review_states_are_omitted(database: Database) -> None:
    for index, state in enumerate(("merged", "superseded", "qa_rejected", "stale")):
        _seed_review(database, review_id=f"review-terminal-{index}", state=state)
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "review"] == []


def test_observes_packet_residual(database: Database) -> None:
    _seed_packet(database, packet_id="packet-3", state="returned")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    packets = [r for r in inventory.residuals if r.kind == "packet"]
    assert len(packets) == 1
    residual = packets[0]
    assert residual.kind == "packet"
    assert residual.identity == "packet-3"
    assert residual.state == "returned"
    assert residual.blocking is True
    _assert_revision(residual)


def test_observes_child_residual_for_issue_session(database: Database) -> None:
    """Sol correction 8e5d1413 (required test 1): the lifecycle
    ``agent_id`` and the invocation ``tool_use_id`` are distinct
    namespaces -- the packet is bound to this started child only
    through an evidenced ``lead_child_invocations`` row, never by
    writing the child id into ``tool_use_id``."""

    _seed_assignment(database, session_id=SESSION, state="published")
    _seed_packet(
        database, packet_id="packet-owner", state="reserved", tool_use_id="toolu_123"
    )
    _seed_child(database, session_id=SESSION, child_id="agent-1", state="started")
    _seed_invocation(database, child_id="agent-1", tool_use_id="toolu_123")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    children = [r for r in inventory.residuals if r.kind == "child"]
    assert len(children) == 1
    residual = children[0]
    assert residual.kind == "child"
    assert residual.identity == "agent-1"
    assert residual.state == "started"
    assert residual.blocking is True
    _assert_revision(residual)


def test_completed_child_and_unrelated_session_are_not_observed(
    database: Database,
) -> None:
    """The completed child is bound to the packet through an evidenced
    invocation row -- it is excluded because it is no longer
    ``started``, not because it is unbound. The second child is both
    unbound and on a session the issue does not hold an assignment
    for."""

    _seed_assignment(database, session_id=SESSION, state="published")
    _seed_packet(
        database,
        packet_id="packet-owner",
        state="reserved",
        tool_use_id="toolu_done",
    )
    _seed_child(database, session_id=SESSION, child_id="child-done", state="completed")
    _seed_invocation(database, child_id="child-done", tool_use_id="toolu_done")
    _seed_child(
        database, session_id="other-session", child_id="child-2", state="started"
    )
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "child"] == []


# --- INFRA-322: exact per-child packet ownership, not session or
# --- issue-level existential inference (Sol 508046b3, packet C02) ---


def test_shared_session_child_with_no_packet_blocks_no_issue(
    database: Database,
) -> None:
    """Production shape: four issues each hold their own live assignment
    on the SAME lead session; one started child on that session with NO
    packet -- so no ``tool_use_id`` binding is even possible -- for any
    of them must not be attributed to any of the four, and each issue's
    other residuals (assignment/claim) are unchanged."""

    issues = ["INFRA-910", "INFRA-911", "INFRA-912", "INFRA-913"]
    for index, issue in enumerate(issues):
        database.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, instruction_id, queue_transition, "
            "state, created_at, updated_at"
            ") VALUES (?, 1, ?, ?, ?, ?, 'max-a', 'instruction-1', "
            "'transition-1', 'published', ?, ?)",
            (
                f"assignment-shared-{index}",
                PROJECT,
                issue,
                f"cell-{index}",
                SESSION,
                NOW,
                NOW,
            ),
        )
    _seed_child(database, session_id=SESSION, child_id="child-shared", state="started")

    for issue in issues:
        inventory = observe_residuals(database, project_key=PROJECT, issue_id=issue)
        assert [r for r in inventory.residuals if r.kind == "child"] == []
        assignments = [r for r in inventory.residuals if r.kind == "assignment"]
        assert len(assignments) == 1


def test_same_issue_owned_child_blocks_only_that_issue(database: Database) -> None:
    """A reserved packet for issue A on the shared session, bound to the
    started child through an evidenced invocation row, produces BOTH a
    child residual and a packet residual for A -- and neither for a
    sibling issue B on the same session with no packet of its own (Sol
    508046b3, packet C02 custody requirement: true same-issue child
    custody still blocks)."""

    issue_a = "INFRA-920"
    issue_b = "INFRA-921"
    for issue, cell in ((issue_a, "cell-a"), (issue_b, "cell-b")):
        _seed_assignment(
            database,
            assignment_id=f"assignment-owned-{issue}",
            issue_id=issue,
            cell_id=cell,
            session_id=SESSION,
        )
    _seed_packet(
        database,
        packet_id="packet-owned-a",
        issue_id=issue_a,
        session_id=SESSION,
        cell_id="cell-a",
        state="reserved",
        tool_use_id="toolu_owned",
    )
    _seed_child(database, session_id=SESSION, child_id="agent-owned", state="started")
    _seed_invocation(database, child_id="agent-owned", tool_use_id="toolu_owned")

    inventory_a = observe_residuals(database, project_key=PROJECT, issue_id=issue_a)
    children_a = [r for r in inventory_a.residuals if r.kind == "child"]
    assert [c.identity for c in children_a] == ["agent-owned"]
    assert children_a[0].blocking is True
    packets_a = [r for r in inventory_a.residuals if r.kind == "packet"]
    assert [p.identity for p in packets_a] == ["packet-owned-a"]

    inventory_b = observe_residuals(database, project_key=PROJECT, issue_id=issue_b)
    assert [r for r in inventory_b.residuals if r.kind == "child"] == []
    assert [r for r in inventory_b.residuals if r.kind == "packet"] == []


@pytest.mark.parametrize(
    "packet_state,expect_child",
    [
        ("planned", True),
        ("returned", True),
        ("reserved", True),
        ("accepted", False),
        ("failed", False),
        ("rejected", False),
    ],
)
def test_child_ownership_follows_packet_nonterminal_states(
    database: Database, packet_state: str, expect_child: bool
) -> None:
    """A ``planned`` (non-blocking on its own) or ``returned`` packet
    bound to the started child through an evidenced invocation row
    still attributes it -- ``_PACKET_NONTERMINAL_STATES`` governs
    attribution here, not whether the packet itself blocks. Only a
    settled terminal packet state (``accepted``/``failed``/``rejected``)
    leaves the child unattributed, per Sol 508046b3 packet C02's
    "terminal ... packets do not manufacture child ownership"."""

    _seed_assignment(database, session_id=SESSION, state="published")
    _seed_packet(
        database,
        packet_id="packet-state-check",
        state=packet_state,
        tool_use_id="toolu_state_check",
    )
    _seed_child(
        database, session_id=SESSION, child_id="agent-state-check", state="started"
    )
    _seed_invocation(
        database, child_id="agent-state-check", tool_use_id="toolu_state_check"
    )
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    children = [r for r in inventory.residuals if r.kind == "child"]
    if expect_child:
        assert [c.identity for c in children] == ["agent-state-check"]
    else:
        assert children == []


def test_packet_in_unassigned_session_does_not_own_child(database: Database) -> None:
    """The packet is bound to the child through an evidenced invocation
    row -- that binding alone is not enough. The child's OWN session is
    not named by any of the issue's live assignments, so it is still
    not attributed: attribution requires BOTH the invocation binding
    AND the assignment-session scoping (that scoping is unchanged by
    Sol 508046b3, packet C02)."""

    other_session = "session-not-assigned"
    _seed_assignment(database, session_id=SESSION, state="published")
    _seed_packet(
        database,
        packet_id="packet-wrong-session",
        state="reserved",
        tool_use_id="toolu_wrong_session",
    )
    _seed_child(
        database,
        session_id=other_session,
        child_id="agent-wrong-session",
        state="started",
    )
    _seed_invocation(
        database,
        session_id=other_session,
        child_id="agent-wrong-session",
        tool_use_id="toolu_wrong_session",
    )
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "child"] == []


def test_planned_packet_does_not_gain_a_sibling_issues_bound_child(
    database: Database,
) -> None:
    """Sol 8e5d1413 / 508046b3 packet C02, required test 2 (first half):
    independent temporary-database repro, case 1 -- issues A and B
    share session S with distinct invocation and lifecycle ids. A has a
    live assignment and an unspawned ``planned`` packet with NULL
    ``tool_use_id`` (nothing reserved it yet, so nothing to bind). B
    has a live assignment and a ``reserved`` packet bound, through an
    evidenced invocation row, to agent-b (``tool_use_id=toolu_b``),
    which is started on S. The old session-level ("A has SOME
    nonterminal packet on S") rule incorrectly attributed agent-b to A
    too; ``observe_residuals(A)`` must report A's planned packet as
    non-blocking and NO child residual -- an unspawned planned packet
    never inherits another issue's child -- while ``observe_residuals(B)``
    reports its reserved packet AND agent-b, both blocking."""

    issue_a = "INFRA-930"
    issue_b = "INFRA-931"
    _seed_assignment(
        database,
        assignment_id="assignment-a",
        issue_id=issue_a,
        cell_id="cell-a",
        session_id=SESSION,
    )
    _seed_assignment(
        database,
        assignment_id="assignment-b",
        issue_id=issue_b,
        cell_id="cell-b",
        session_id=SESSION,
    )
    _seed_packet(
        database,
        packet_id="packet-a-planned",
        issue_id=issue_a,
        session_id=SESSION,
        cell_id="cell-a",
        state="planned",
    )
    _seed_packet(
        database,
        packet_id="packet-b-reserved",
        issue_id=issue_b,
        session_id=SESSION,
        cell_id="cell-b",
        state="reserved",
        tool_use_id="toolu_b",
    )
    _seed_child(database, session_id=SESSION, child_id="agent-b", state="started")
    _seed_invocation(database, child_id="agent-b", tool_use_id="toolu_b")

    inventory_a = observe_residuals(database, project_key=PROJECT, issue_id=issue_a)
    assert [r for r in inventory_a.residuals if r.kind == "child"] == []
    packets_a = [r for r in inventory_a.residuals if r.kind == "packet"]
    assert [p.identity for p in packets_a] == ["packet-a-planned"]
    assert packets_a[0].blocking is False

    inventory_b = observe_residuals(database, project_key=PROJECT, issue_id=issue_b)
    children_b = [r for r in inventory_b.residuals if r.kind == "child"]
    assert [c.identity for c in children_b] == ["agent-b"]
    assert children_b[0].blocking is True
    packets_b = [r for r in inventory_b.residuals if r.kind == "packet"]
    assert [p.identity for p in packets_b] == ["packet-b-reserved"]
    assert packets_b[0].blocking is True


def test_distinct_bound_children_each_issue_gets_only_its_own(
    database: Database,
) -> None:
    """Sol 8e5d1413 / 508046b3, packet C02, required test 2 (second
    half): both issues have nonterminal (``reserved``) packets on the
    same shared session, each bound through its OWN evidenced
    invocation row -- distinct lifecycle ``agent_id`` and invocation
    ``tool_use_id`` -- to its own distinct started child; each
    inventory attributes only its own child."""

    issue_a = "INFRA-940"
    issue_b = "INFRA-941"
    _seed_assignment(
        database,
        assignment_id="assignment-a",
        issue_id=issue_a,
        cell_id="cell-a",
        session_id=SESSION,
    )
    _seed_assignment(
        database,
        assignment_id="assignment-b",
        issue_id=issue_b,
        cell_id="cell-b",
        session_id=SESSION,
    )
    _seed_packet(
        database,
        packet_id="packet-a",
        issue_id=issue_a,
        session_id=SESSION,
        cell_id="cell-a",
        state="reserved",
        tool_use_id="toolu_a",
    )
    _seed_packet(
        database,
        packet_id="packet-b",
        issue_id=issue_b,
        session_id=SESSION,
        cell_id="cell-b",
        state="reserved",
        tool_use_id="toolu_b",
    )
    _seed_child(database, session_id=SESSION, child_id="agent-a", state="started")
    _seed_child(database, session_id=SESSION, child_id="agent-b", state="started")
    _seed_invocation(database, child_id="agent-a", tool_use_id="toolu_a")
    _seed_invocation(database, child_id="agent-b", tool_use_id="toolu_b")

    inventory_a = observe_residuals(database, project_key=PROJECT, issue_id=issue_a)
    assert [
        r.identity for r in inventory_a.residuals if r.kind == "child"
    ] == ["agent-a"]

    inventory_b = observe_residuals(database, project_key=PROJECT, issue_id=issue_b)
    assert [
        r.identity for r in inventory_b.residuals if r.kind == "child"
    ] == ["agent-b"]


def test_returned_packet_with_bound_child_blocks(database: Database) -> None:
    """Sol 508046b3, packet C02, required test 3 (first half): a
    ``returned`` packet is itself blocking, and its bound child is also
    attributed and blocking -- ``returned`` is a member of
    ``_PACKET_NONTERMINAL_STATES`` just like ``reserved``."""

    _seed_assignment(database, session_id=SESSION, state="published")
    _seed_packet(
        database,
        packet_id="packet-returned",
        state="returned",
        tool_use_id="toolu_returned",
    )
    _seed_child(
        database, session_id=SESSION, child_id="agent-returned", state="started"
    )
    _seed_invocation(database, child_id="agent-returned", tool_use_id="toolu_returned")

    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    packets = [r for r in inventory.residuals if r.kind == "packet"]
    assert [p.identity for p in packets] == ["packet-returned"]
    assert packets[0].blocking is True
    children = [r for r in inventory.residuals if r.kind == "child"]
    assert [c.identity for c in children] == ["agent-returned"]
    assert children[0].blocking is True


def test_unbound_child_is_not_attributed_but_reserved_packet_still_blocks(
    database: Database,
) -> None:
    """Sol 8e5d1413 / 508046b3, packet C02, required test 3 (second
    half): A's ``reserved`` packet is bound, through an evidenced
    invocation row, to agent-owned, and a SECOND started child on the
    same session with NO ``lead_child_invocations`` row at all (a
    genuinely UNBOUND child, never an artificial non-equal id) is not
    attributed to A -- but A's reserved packet still blocks regardless
    of whether its own child can be attributed."""

    _seed_assignment(database, session_id=SESSION, state="published")
    _seed_packet(
        database,
        packet_id="packet-reserved",
        state="reserved",
        tool_use_id="toolu_owned",
    )
    _seed_child(database, session_id=SESSION, child_id="agent-owned", state="started")
    _seed_invocation(database, child_id="agent-owned", tool_use_id="toolu_owned")
    _seed_child(database, session_id=SESSION, child_id="agent-unbound", state="started")

    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    children = [r for r in inventory.residuals if r.kind == "child"]
    assert [c.identity for c in children] == ["agent-owned"]
    packets = [r for r in inventory.residuals if r.kind == "packet"]
    assert [p.identity for p in packets] == ["packet-reserved"]
    assert packets[0].blocking is True


def test_ambiguous_child_binding_blocks_as_ambiguous(database: Database) -> None:
    """Sol 8e5d1413's required "missing or ambiguous ... evidence"
    test: agent-1 carries TWO distinct ``lead_child_invocations`` rows
    (toolu_1, toolu_2) in the same session. toolu_2 is this issue's own
    reserved packet -- the binding is AMBIGUOUS (more than one
    candidate tool-use id), but since one candidate matches this
    issue's nonterminal packet, this issue fails CLOSED: the child is a
    blocking residual with ``state="ambiguous"``, never silently
    dropped and never guessed as a clean ``"started"`` match."""

    _seed_assignment(database, session_id=SESSION, state="published")
    _seed_packet(
        database,
        packet_id="packet-ambiguous",
        state="reserved",
        tool_use_id="toolu_2",
    )
    _seed_child(database, session_id=SESSION, child_id="agent-1", state="started")
    _seed_invocation(database, child_id="agent-1", tool_use_id="toolu_1")
    _seed_invocation(database, child_id="agent-1", tool_use_id="toolu_2")

    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    children = [r for r in inventory.residuals if r.kind == "child"]
    assert [c.identity for c in children] == ["agent-1"]
    assert children[0].state == "ambiguous"
    assert children[0].blocking is True
    _assert_revision(children[0])


def test_ambiguous_child_not_matching_this_issue_is_not_a_residual(
    database: Database,
) -> None:
    """The mirror case: agent-1 is ambiguously bound to toolu_1/toolu_2,
    but NEITHER candidate names one of this issue's nonterminal
    packets -- the ambiguity belongs to some other (or no) issue, so
    this issue reports no child residual at all."""

    _seed_assignment(database, session_id=SESSION, state="published")
    _seed_packet(
        database,
        packet_id="packet-unrelated",
        state="reserved",
        tool_use_id="toolu_other",
    )
    _seed_child(database, session_id=SESSION, child_id="agent-1", state="started")
    _seed_invocation(database, child_id="agent-1", tool_use_id="toolu_1")
    _seed_invocation(database, child_id="agent-1", tool_use_id="toolu_2")

    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "child"] == []


def test_owned_child_not_attributed_when_invocation_token_reused_in_foreign_session(
    database: Database,
) -> None:
    """Sol correction 6fab3b62: the match is on the (session, invocation)
    PAIR, never the invocation id alone. Issue A's live assignment (and
    therefore its ``session_ids`` scope) is on S-A, where agent-b is
    started and evidenced-bound to ``toolu_x`` -- a genuinely CORRECT
    per-session binding. But the nonterminal ``subagent_packets`` row
    that reserved ``toolu_x`` is A's own STALE packet left over on a
    DIFFERENT session, S-B (e.g. a prior lead session for the same
    issue). The old flat-``tool_use_id`` set ignored which session
    reserved the packet and attributed agent-b anyway; the
    session-scoped pair match must not, since the packet's own session
    (S-B) never equals agent-b's session (S-A): A's inventory reports
    no child residual, and its reserved packet residual is unaffected."""

    session_a = "session-a"
    session_b = "session-b"

    _seed_assignment(database, session_id=session_a)
    _seed_packet(
        database,
        packet_id="packet-a",
        session_id=session_b,
        state="reserved",
        tool_use_id="toolu_x",
    )
    _seed_child(database, session_id=session_a, child_id="agent-b")
    _seed_invocation(
        database, session_id=session_a, child_id="agent-b", tool_use_id="toolu_x"
    )

    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "child"] == []
    packets = [r for r in inventory.residuals if r.kind == "packet"]
    assert [p.identity for p in packets] == ["packet-a"]
    assert packets[0].blocking is True


def test_owned_child_not_attributed_across_sessions_with_assignment_history_in_both(
    database: Database,
) -> None:
    """Sol 6fab3b62's required "assignment history in both sessions"
    test: issue A carries a SUPERSEDED assignment on S-B (an earlier
    epoch, excluded from the live ``session_ids`` scope) and its
    currently ACKNOWLEDGED assignment on S-A. A's own nonterminal
    packet is the STALE one still sitting on S-B (``toolu_x``, never
    cleaned up from that earlier epoch); agent-b is started and
    evidenced-bound to that SAME ``toolu_x`` token on the CURRENT
    session S-A. Having once held an assignment on S-B must not let A
    inherit agent-b's binding on S-A merely because the token
    coincides: the packet's own session (S-B) still never equals
    agent-b's session (S-A)."""

    session_a = "session-a"
    session_b = "session-b"

    _seed_assignment(
        database,
        assignment_id="assignment-superseded",
        session_id=session_b,
        state="superseded",
    )
    _seed_assignment(
        database,
        assignment_id="assignment-current",
        session_id=session_a,
        state="acknowledged",
    )
    _seed_packet(
        database,
        packet_id="packet-a",
        session_id=session_b,
        state="reserved",
        tool_use_id="toolu_x",
    )
    _seed_child(database, session_id=session_a, child_id="agent-b")
    _seed_invocation(
        database, session_id=session_a, child_id="agent-b", tool_use_id="toolu_x"
    )

    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "child"] == []
    packets = [r for r in inventory.residuals if r.kind == "packet"]
    assert [p.identity for p in packets] == ["packet-a"]


def test_ambiguous_child_candidates_in_a_foreign_session_never_count(
    database: Database,
) -> None:
    """The ambiguous-binding mirror of the cross-session case: agent-1
    is started on the issue's own live session S-A and ambiguously
    bound there (two distinct invocation rows) to ``toolu_1``/
    ``toolu_2``; this issue's own reserved packet carrying ``toolu_2``
    sits on a DIFFERENT session S-B. The candidate id matches, but its
    session (S-A) does not equal the packet's session (S-B), so the
    pair never matches: no child residual is reported."""

    session_a = "session-a"
    session_b = "session-b"

    _seed_assignment(database, session_id=session_a)
    _seed_packet(
        database,
        packet_id="packet-a",
        session_id=session_b,
        state="reserved",
        tool_use_id="toolu_2",
    )
    _seed_child(database, session_id=session_a, child_id="agent-1")
    _seed_invocation(
        database, session_id=session_a, child_id="agent-1", tool_use_id="toolu_1"
    )
    _seed_invocation(
        database, session_id=session_a, child_id="agent-1", tool_use_id="toolu_2"
    )

    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "child"] == []


def test_observes_claim_residual(database: Database) -> None:
    _seed_claim(database, claim_id="claim-2", state="active")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    claims = [r for r in inventory.residuals if r.kind == "claim"]
    assert len(claims) == 1
    residual = claims[0]
    assert residual.kind == "claim"
    assert residual.identity == "claim-2"
    assert residual.state == "active"
    assert residual.blocking is True
    _assert_revision(residual)


def test_closed_claim_is_not_observed(database: Database) -> None:
    _seed_claim(database, claim_id="claim-closed", state="closed")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "claim"] == []


def test_observes_assignment_residual(database: Database) -> None:
    _seed_assignment(
        database, assignment_id="assignment-2", state="acknowledged"
    )
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assignments = [r for r in inventory.residuals if r.kind == "assignment"]
    assert len(assignments) == 1
    residual = assignments[0]
    assert residual.kind == "assignment"
    assert residual.identity == "assignment-2"
    assert residual.state == "acknowledged"
    assert residual.blocking is True
    _assert_revision(residual)


def test_superseded_assignment_is_not_observed(database: Database) -> None:
    _seed_assignment(
        database, assignment_id="assignment-superseded", state="superseded"
    )
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "assignment"] == []


def test_observes_work_node_residual(database: Database) -> None:
    _seed_work_node(database, node_id="node-2", state="blocked")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    nodes = [r for r in inventory.residuals if r.kind == "work_node"]
    assert len(nodes) == 1
    residual = nodes[0]
    assert residual.kind == "work_node"
    assert residual.identity == "node-2"
    assert residual.state == "blocked"
    assert residual.blocking is True
    _assert_revision(residual)


def test_the_issues_own_unbound_node_is_not_a_residual(database: Database) -> None:
    """INFRA-454 (INFRA-426/427's live shape): the issue's one node has no
    binding row. The issue's Done write completes it, so it does not
    block that same Done write."""

    _seed_work_node(database, node_id="node-own", state="planned", own_node=True)
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "work_node"] == []


def test_two_unbound_nodes_of_the_issue_are_both_residuals(
    database: Database,
) -> None:
    """Two unbound nodes are ambiguous: neither is the own node."""

    _seed_work_node(database, node_id="node-a", state="planned", own_node=True)
    _seed_work_node(database, node_id="node-b", state="running", own_node=True)
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r.identity for r in inventory.blocking if r.kind == "work_node"] == [
        "node-a",
        "node-b",
    ]


def test_terminal_work_node_states_are_omitted(database: Database) -> None:
    _seed_work_node(database, node_id="node-done", state="done")
    _seed_work_node(database, node_id="node-cancelled", state="cancelled")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "work_node"] == []


# --- revision fingerprint (INFRA-274, second reviewer correction) ------


def _only_work_node(database: Database) -> NonterminalResidual:
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    nodes = [r for r in inventory.residuals if r.kind == "work_node"]
    assert len(nodes) == 1
    return nodes[0]


def test_work_node_revision_is_stable_across_identical_reads(
    database: Database,
) -> None:
    _seed_work_node(database, node_id="node-stable", state="planned")
    first = _only_work_node(database)
    second = _only_work_node(database)
    assert first.revision == second.revision


def test_work_node_revision_changes_when_state_and_content_change(
    database: Database,
) -> None:
    """The exact scenario the second reviewer correction's packet 2
    requires: re-scoping a covered node under its SAME identity must
    produce a DIFFERENT revision, so a frozen disposition can detect
    it changed underneath the coverage it was decided against."""

    _seed_work_node(database, node_id="node-same-id", state="planned")
    before = _only_work_node(database)

    database.execute(
        "UPDATE work_nodes SET state = 'running', title = 'do a new thing', "
        "updated_at = ? WHERE node_id = 'node-same-id'",
        (NOW,),
    )
    after = _only_work_node(database)

    assert before.identity == after.identity == "node-same-id"
    assert before.revision != after.revision


def test_observes_handoff_residual_for_issue_cell(database: Database) -> None:
    _seed_claim(database, claim_id="claim-3", cell_id=CELL, state="active")
    _seed_handoff(database, handoff_id="handoff-1", cell_id=CELL, state="submitted")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    handoffs = [r for r in inventory.residuals if r.kind == "handoff"]
    assert len(handoffs) == 1
    residual = handoffs[0]
    assert residual.kind == "handoff"
    assert residual.identity == "handoff-1"
    assert residual.state == "submitted"
    assert residual.blocking is True
    _assert_revision(residual)


def test_handoff_for_unclaimed_cell_is_not_observed(database: Database) -> None:
    # No active work claim for the issue -- the cell is out of scope.
    _seed_handoff(database, handoff_id="handoff-orphan", cell_id="other-cell")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert [r for r in inventory.residuals if r.kind == "handoff"] == []


def test_acknowledged_newest_handoff_is_observed_but_not_blocking(
    database: Database,
) -> None:
    """A consumed rotation (newest handoff ``acknowledged``) never blocks
    completion; it is reported only as a non-blocking observation."""

    _seed_claim(database, claim_id="claim-4", cell_id=CELL, state="active")
    _seed_handoff(database, handoff_id="handoff-2", cell_id=CELL, state="acknowledged")
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    handoffs = [r for r in inventory.residuals if r.kind == "handoff"]
    assert len(handoffs) == 1
    residual = handoffs[0]
    assert residual.kind == "handoff"
    assert residual.identity == "handoff-2"
    assert residual.state == "acknowledged"
    assert residual.blocking is False
    _assert_revision(residual)
    assert [r for r in inventory.blocking if r.kind == "handoff"] == []


def test_only_the_newest_handoff_per_cell_is_observed(database: Database) -> None:
    """An older submitted handoff superseded by a newer consumed one is a
    stale historical row and must not block (mirrors the newest-row read
    every real handoff consumer performs)."""

    _seed_claim(database, claim_id="claim-5", cell_id=CELL, state="active")
    database.execute(
        "INSERT INTO handoffs(handoff_id, cell_id, state, document_json, "
        "markdown, created_at, updated_at) VALUES (?, ?, 'submitted', '{}', "
        "'# old', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
        ("handoff-old", CELL),
    )
    _seed_handoff(
        database, handoff_id="handoff-new", cell_id=CELL, state="acknowledged"
    )
    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    handoffs = [r for r in inventory.residuals if r.kind == "handoff"]
    assert [h.identity for h in handoffs] == ["handoff-new"]
    assert [r for r in inventory.blocking if r.kind == "handoff"] == []


# --- resolver rules: same_scope / new_scope / obsolete ------------------


def test_same_scope_accepted() -> None:
    inventory = _inventory((BLOCKING_RESIDUAL,))
    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    resolution = resolve_residual_disposition(inventory, decision)
    assert resolution.result == "same_scope"
    assert resolution.reason == DISPOSITION_ACCEPTED
    assert resolution.decision is decision


def test_new_scope_accepted_with_follow_up() -> None:
    inventory = _inventory((BLOCKING_RESIDUAL,))
    decision = ResidualDecision(
        kind="new_scope",
        decided_by="operator-1",
        evidence={},
        follow_up_issue_id="INFRA-901",
    )
    resolution = resolve_residual_disposition(inventory, decision)
    assert resolution.result == "new_scope"
    assert resolution.reason == DISPOSITION_ACCEPTED


def test_obsolete_accepted_with_evidence() -> None:
    inventory = _inventory((BLOCKING_RESIDUAL,))
    decision = ResidualDecision(
        kind="obsolete",
        decided_by="operator-1",
        evidence={"event_id": "evt-1"},
    )
    resolution = resolve_residual_disposition(inventory, decision)
    assert resolution.result == "obsolete"
    assert resolution.reason == DISPOSITION_ACCEPTED


# --- determinism / sorting ----------------------------------------------


def test_residuals_are_sorted_by_kind_then_identity(database: Database) -> None:
    _seed_work_node(database, node_id="node-z", state="planned")
    _seed_claim(database, claim_id="claim-z", state="active")
    _seed_review(database, review_id="review-z", state="blocked")
    _seed_packet(database, packet_id="packet-z", state="reserved")

    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    kinds_and_ids = [(r.kind, r.identity) for r in inventory.residuals]
    assert kinds_and_ids == sorted(kinds_and_ids)


def test_observe_residuals_is_deterministic_across_calls(database: Database) -> None:
    _seed_claim(database, claim_id="claim-a", state="active")
    _seed_claim(database, claim_id="claim-b", cell_id="cell-2", state="active")
    first = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    second = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert first.residuals == second.residuals


# --- observe_residuals never opens a transaction ------------------------


def test_observe_residuals_never_opens_a_transaction(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_claim(database, claim_id="claim-5", state="active")

    def _forbidden_transaction() -> None:
        raise AssertionError("observe_residuals must never open a transaction")

    monkeypatch.setattr(Database, "transaction", lambda self: _forbidden_transaction())

    inventory = observe_residuals(database, project_key=PROJECT, issue_id=ISSUE)
    assert inventory.is_clear is False
