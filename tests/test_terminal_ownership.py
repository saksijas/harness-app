"""Tests for the canonical terminal ownership finalizer (INFRA-322).

Every row is seeded through real ``Database.execute`` calls (mirroring
``tests/test_residual_completion.py`` and ``tests/test_completion_
barrier.py``'s own seeding style), and :func:`settle_issue_ownership_in`
is driven for real against a migrated database -- never mocked.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.terminal_ownership import (
    ACCEPTANCE_PENDING,
    ACTIVE_CLAIM,
    AMBIGUOUS_CHILD,
    CONTINUATION_CLAIM_UNPROVEN,
    CONTRADICTORY_SETTLEMENT,
    HELD_REASONS,
    LEGACY_CLAIM_UNASSOCIATED,
    NO_SETTLED_MERGE,
    NONTERMINAL_PACKET,
    NONTERMINAL_REVIEW,
    OWNED_CHILD,
    PENDING_CORRECTION,
    REVIEW_CUSTODY_ACTIVE,
    TERMINAL_SETTLED_EVENT,
    WORK_NODE_ACTIVE,
    OwnershipSettlement,
    ProjectionDrift,
    contradictory_settlements,
    projection_drift_issues,
    settle_issue_ownership_in,
    terminal_residue_issues,
)
from hermes_orchestrator.work_claims import WorkClaims

PROJECT = "demo"
ISSUE = "INFRA-900"
CELL = "cell-1"
SESSION = "session-1"
NOW = datetime(2026, 8, 1, tzinfo=UTC)
STAMP = NOW.isoformat()
MERGE_SHA = "d" * 40


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def events(database: Database) -> EventStore:
    return EventStore(database)


@pytest.fixture
def assignments(database: Database, events: EventStore) -> LeadAssignments:
    return LeadAssignments(database, events=events, now=lambda: NOW)


@pytest.fixture
def claims(database: Database, events: EventStore) -> WorkClaims:
    return WorkClaims(database, events=events, now=lambda: NOW)


# --- durable-row seeding helpers ---------------------------------------


def _seed_admitted_issue(
    database: Database,
    *,
    issue_id: str = ISSUE,
    state: str = IssueState.REVIEW.value,
) -> None:
    database.execute(
        "INSERT INTO admitted_issues("
        "issue_id, project_key, priority, state, instruction_id, "
        "dependency_ready, overlap_risk, admitted_at, updated_at"
        ") VALUES (?, ?, 2, ?, ?, 1, 0, ?, ?)",
        (issue_id, PROJECT, state, f"instruction-{issue_id}", STAMP, STAMP),
    )


def _seed_review(
    database: Database,
    *,
    review_id: str,
    issue_id: str = ISSUE,
    state: str = "merged",
    merge_sha: str | None = MERGE_SHA,
) -> None:
    database.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, 'org/repo', 'branch-1', 1, 'deadbeef', ?, ?, "
        "NULL, NULL, ?, ?)",
        (
            review_id,
            PROJECT,
            issue_id,
            f"event-{review_id}",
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
    issue_id: str = ISSUE,
    project_key: str = PROJECT,
    state: str = "settled",
    candidate_sha: str = "deadbeef",
    merge_sha: str | None = MERGE_SHA,
    updated_at: str = STAMP,
) -> None:
    """Seed one ``merge_settlements`` row.

    Defaults are PRODUCTION-SHAPED matching evidence: ``candidate_sha``
    equals the reviewed sha every ``_seed_review`` call writes
    (``'deadbeef'``) and ``merge_sha`` equals ``MERGE_SHA`` -- the same
    values a real merge settlement carries for the review it settles.
    A test proving a contradictory-settlement hold overrides
    ``candidate_sha``/``merge_sha``/``project_key``/``issue_id``
    explicitly. ``updated_at`` (INFRA-349) is the epoch cutoff
    :func:`~hermes_orchestrator.terminal_ownership.settle_issue_
    ownership_in` reads as ``settled_at`` -- a test proving the epoch
    rule overrides it to a timestamp strictly before a continuation
    assignment's own ``created_at``.
    """

    database.execute(
        "INSERT INTO merge_settlements("
        "settlement_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, base_sha, candidate_sha, thread_id, thread_generation, "
        "manifest_version, path, state, merge_sha, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, 'org/repo', 'branch-1', 1, ?, ?, ?, 1, 1, "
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
            updated_at,
        ),
    )


def _seed_merged_settled(
    database: Database,
    *,
    review_id: str = "review-1",
    issue_id: str = ISSUE,
    settlement_state: str = "settled",
    settled_at: str = STAMP,
) -> None:
    _seed_review(database, review_id=review_id, issue_id=issue_id)
    _seed_settlement(
        database,
        settlement_id=review_id,
        issue_id=issue_id,
        state=settlement_state,
        updated_at=settled_at,
    )


def _seed_claim(
    database: Database,
    *,
    claim_id: str = "claim-1",
    project_key: str = PROJECT,
    issue_id: str = ISSUE,
    cell_id: str = CELL,
    role: str = "development",
    child_lane: str = "",
    state: str = "active",
    opened_at: str = STAMP,
) -> None:
    database.execute(
        "INSERT INTO work_claims("
        "claim_id, project_key, issue_id, cell_id, role, child_lane, state, "
        "opened_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            claim_id,
            project_key,
            issue_id,
            cell_id,
            role,
            child_lane,
            state,
            opened_at,
            opened_at,
        ),
    )


def _seed_assignment(
    database: Database,
    *,
    assignment_id: str = "assignment-1",
    issue_id: str = ISSUE,
    session_id: str = SESSION,
    cell_id: str = CELL,
    state: str = "published",
    created_at: str = STAMP,
    work_claim_id: str | None = None,
) -> None:
    """Seed one ``lead_assignments`` row.

    ``work_claim_id`` (INFRA-349 correction 518079a3) defaults to
    ``None`` -- the shape every pre-existing test in this module uses,
    which the finalizer's "legacy active claim with no assignment
    linkage at all" fallback disposes of exactly as it did before this
    correction (see ``terminal_ownership.settle_issue_ownership_in``'s
    docstring). A test proving the linkage rule itself passes the exact
    ``work_claims.claim_id`` this assignment was composed with, mirroring
    ``issue_targeting.py``'s own ``work_claim_id`` column population.
    """

    database.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, created_at, updated_at, work_claim_id"
        ") VALUES (?, 1, ?, ?, ?, ?, 'max-a', 'instruction-1', "
        "'transition-1', ?, ?, ?, ?)",
        (
            assignment_id,
            PROJECT,
            issue_id,
            cell_id,
            session_id,
            state,
            created_at,
            created_at,
            work_claim_id,
        ),
    )


def _seed_hold(
    database: Database,
    *,
    assignment_id: str = "assignment-1",
    issue_id: str = ISSUE,
    session_id: str = SESSION,
) -> None:
    database.execute(
        "INSERT INTO assignment_replay_holds("
        "assignment_id, project_key, issue_id, session_id, reason, held_at, "
        "released_at, release_reason, successor_assignment_id"
        ") VALUES (?, ?, ?, ?, 'reboot', ?, NULL, NULL, NULL)",
        (assignment_id, PROJECT, issue_id, session_id, STAMP),
    )


def _seed_acceptance_gate(
    database: Database,
    *,
    issue_id: str = ISSUE,
    state: str = "pending",
) -> None:
    database.execute(
        "INSERT INTO acceptance_gates("
        "issue_id, instruction_id, predicates_json, state, evidence_json, "
        "created_at, updated_at"
        ") VALUES (?, 'instruction-1', '[\"predicate\"]', ?, NULL, ?, ?)",
        (issue_id, state, STAMP, STAMP),
    )


def _seed_correction(
    database: Database,
    *,
    correction_id: str = "correction-1",
    issue_id: str = ISSUE,
    state: str = "pending",
) -> None:
    database.execute(
        "INSERT INTO lead_corrections("
        "correction_id, project_key, issue_id, source, repository, branch, "
        "pr_number, reviewed_sha, packets_json, state, created_at, "
        "acknowledged_at"
        ") VALUES (?, ?, ?, 'codex_review', 'org/repo', 'branch-1', 1, "
        "'deadbeef', '[]', ?, ?, NULL)",
        (correction_id, PROJECT, issue_id, state, STAMP),
    )


def _seed_packet(
    database: Database,
    *,
    packet_id: str = "packet-1",
    issue_id: str = ISSUE,
    session_id: str = SESSION,
    cell_id: str = CELL,
    state: str = "reserved",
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
            STAMP,
            STAMP,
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
        (session_id, child_id, state, STAMP),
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
        (session_id, child_id, tool_use_id, source, STAMP),
    )


def _seed_work_node(
    database: Database,
    *,
    node_id: str = "node-1",
    issue_id: str = ISSUE,
    state: str = "running",
) -> None:
    database.execute(
        "INSERT INTO work_nodes("
        "node_id, schema_version, project_key, kind, issue_id, title, "
        "state, created_at, updated_at"
        ") VALUES (?, 1, ?, 'roadmap', ?, 'do the thing', ?, ?, ?)",
        (node_id, PROJECT, issue_id, state, STAMP, STAMP),
    )


def _event_count(database: Database, event_type: str) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


def _settle(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
    *,
    issue_id: str = ISSUE,
    review_id: str | None = None,
    close_claims: bool = True,
) -> OwnershipSettlement:
    with database.transaction() as connection:
        return settle_issue_ownership_in(
            connection,
            events=events,
            assignments=assignments,
            claims=claims,
            project_key=PROJECT,
            issue_id=issue_id,
            review_id=review_id,
            now=NOW,
            close_claims=close_claims,
        )


def _assert_zero_writes_hold(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
    expected_reason: str,
    **kwargs: object,
) -> OwnershipSettlement:
    result = _settle(database, events, assignments, claims, **kwargs)  # type: ignore[arg-type]
    assert result.kind == "held"
    assert result.reason == expected_reason
    assert result.retired_assignments == ()
    assert result.closed_claims == ()
    assert result.released_holds == ()
    assert _event_count(database, TERMINAL_SETTLED_EVENT) == 0
    return result


# =====================================================================
# 1. Live shape (INFRA-325-like): settle, then a zero-write replay.
# =====================================================================


def test_settle_retires_live_shape_and_replay_is_already_settled(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database)
    _seed_merged_settled(database, review_id="review-1")
    _seed_claim(database, claim_id="claim-1")
    _seed_assignment(database, assignment_id="assignment-1", state="acknowledged")
    _seed_hold(database, assignment_id="assignment-1")

    result = _settle(database, events, assignments, claims)

    assert result.kind == "settled"
    assert result.issue_id == ISSUE
    assert result.review_id == "review-1"
    assert result.closed_claims == ("claim-1",)
    assert result.retired_assignments == ("assignment-1",)
    assert result.released_holds == ("assignment-1",)
    assert result.reason is None

    assert (
        database.scalar("SELECT state FROM work_claims WHERE claim_id = 'claim-1'")
        == "closed"
    )
    assert (
        database.scalar(
            "SELECT closed_reason FROM work_claims WHERE claim_id = 'claim-1'"
        )
        == "terminal:merged:review-1"
    )
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'assignment-1'"
        )
        == "superseded"
    )
    assert (
        database.scalar(
            "SELECT released_at FROM assignment_replay_holds "
            "WHERE assignment_id = 'assignment-1'"
        )
        is not None
    )
    assert (
        database.scalar(
            "SELECT successor_assignment_id FROM assignment_replay_holds "
            "WHERE assignment_id = 'assignment-1'"
        )
        is None
    )
    assert _event_count(database, TERMINAL_SETTLED_EVENT) == 1

    claim_count_before = database.scalar("SELECT count(*) FROM work_claims")
    assignment_count_before = database.scalar("SELECT count(*) FROM lead_assignments")

    replay = _settle(database, events, assignments, claims)

    assert replay.kind == "already_settled"
    assert replay.issue_id == ISSUE
    assert replay.review_id == "review-1"
    assert replay.retired_assignments == ()
    assert replay.closed_claims == ()
    assert replay.released_holds == ()
    assert replay.reason is None
    assert _event_count(database, TERMINAL_SETTLED_EVENT) == 1
    assert database.scalar("SELECT count(*) FROM work_claims") == claim_count_before
    assert (
        database.scalar("SELECT count(*) FROM lead_assignments")
        == assignment_count_before
    )


# =====================================================================
# 1b. INFRA-349: epoch scoping -- a continuation Hermes publishes AFTER
#     settlement finishes is never retired by that settlement; one
#     published BEFORE settlement (the same epoch) still is.
# =====================================================================

SETTLED_AT = datetime(2026, 8, 1, 17, 36, 0, tzinfo=UTC).isoformat()
BEFORE_SETTLEMENT = datetime(2026, 8, 1, 17, 0, 0, tzinfo=UTC).isoformat()
AFTER_SETTLEMENT = datetime(2026, 8, 1, 17, 52, 18, tzinfo=UTC).isoformat()


def _latest_event_payload(database: Database, event_type: str) -> dict[str, object]:
    row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (event_type,),
    ).fetchone()
    assert row is not None
    return dict(json.loads(row["payload_json"]))


def test_settle_never_retires_a_continuation_published_after_settlement(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """Reproduces the INFRA-284 production shape end to end, and closes
    the Sol correction 518079a3 gap the original version of this test
    could not detect: assignment A opens ``claim-a`` on ``cell-1`` and
    is superseded when Hermes publishes continuation assignment B on
    the SAME cell for remaining planned scope -- ``WorkClaims.open_in``
    deliberately returns ``claim-a`` UNCHANGED (INFRA-222) since it is
    still active, so B is linked to the EXACT SAME ``work_claim_id`` A
    was, reused across the assignment epoch boundary. Settling the
    review must retire nothing of A's claim: A itself is already
    superseded (not a live row at all) and its stale replay hold is
    released as terminal residue, but ``claim-a`` -- proven to be B's
    own linked claim -- is left completely active, and B is reported
    under ``continued_assignments`` rather than held or touched."""

    _seed_admitted_issue(database, state=IssueState.IN_DEVELOPMENT.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(database, claim_id="claim-a", opened_at=BEFORE_SETTLEMENT)
    _seed_assignment(
        database,
        assignment_id="assignment-a",
        state="superseded",
        created_at=BEFORE_SETTLEMENT,
        work_claim_id="claim-a",
    )
    _seed_hold(database, assignment_id="assignment-a")
    _seed_assignment(
        database,
        assignment_id="assignment-b",
        session_id="session-2",
        state="acknowledged",
        created_at=AFTER_SETTLEMENT,
        work_claim_id="claim-a",
    )

    result = _settle(database, events, assignments, claims)

    assert result.kind == "settled"
    assert result.retired_assignments == ()
    assert result.closed_claims == ()
    assert result.released_holds == ("assignment-a",)
    assert result.continued_assignments == ("assignment-b",)

    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'assignment-a'"
        )
        == "superseded"
    )
    # claim-a -- proven to be B's own linked claim -- is never closed.
    assert (
        database.scalar("SELECT state FROM work_claims WHERE claim_id = 'claim-a'")
        == "active"
    )
    # B -- the continuation -- is completely untouched.
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'assignment-b'"
        )
        == "acknowledged"
    )

    payload = _latest_event_payload(database, TERMINAL_SETTLED_EVENT)
    assert payload["continued_assignments"] == ["assignment-b"]
    assert payload["retired_assignments"] == []
    assert payload["closed_claims"] == []
    assert payload["released_holds"] == ["assignment-a"]

    # Replay is a zero-write no-op: A's hold is already released, B is
    # still a live continuation the finalizer must keep leaving alone.
    replay = _settle(database, events, assignments, claims)
    assert replay.kind == "already_settled"
    assert replay.continued_assignments == ("assignment-b",)
    assert _event_count(database, TERMINAL_SETTLED_EVENT) == 1
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'assignment-b'"
        )
        == "acknowledged"
    )
    assert (
        database.scalar("SELECT state FROM work_claims WHERE claim_id = 'claim-a'")
        == "active"
    )


def test_close_claims_false_never_holds_on_a_reused_continuation_claim(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """Sol correction 518079a3's required ``close_claims=False``
    regression: the same reused-claim shape as the test above, but with
    no replay hold seeded at all, so there is nothing else for
    settlement to do. The ``active_claim`` hold must never fire on
    ``claim-a`` merely because it was opened before ``settled_at`` --
    it is proven to be the live continuation's own linked claim, so the
    call proceeds to ``already_settled`` rather than holding."""

    _seed_admitted_issue(database, state=IssueState.IN_DEVELOPMENT.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(database, claim_id="claim-a", opened_at=BEFORE_SETTLEMENT)
    _seed_assignment(
        database,
        assignment_id="assignment-a",
        state="superseded",
        created_at=BEFORE_SETTLEMENT,
        work_claim_id="claim-a",
    )
    _seed_assignment(
        database,
        assignment_id="assignment-b",
        session_id="session-2",
        state="acknowledged",
        created_at=AFTER_SETTLEMENT,
        work_claim_id="claim-a",
    )

    result = _settle(database, events, assignments, claims, close_claims=False)

    assert result.kind == "already_settled"
    assert result.reason is None
    assert result.closed_claims == ()
    assert result.continued_assignments == ("assignment-b",)
    assert (
        database.scalar("SELECT state FROM work_claims WHERE claim_id = 'claim-a'")
        == "active"
    )


def test_continuation_with_null_claim_link_holds_with_zero_writes(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """Required refusal coverage: a continuation assignment naming no
    ``work_claim_id`` at all must never be guessed at -- the WHOLE
    settlement holds, with zero writes, rather than silently retiring
    nothing and reporting the continuation as if its claim were fine."""

    _seed_admitted_issue(database, state=IssueState.IN_DEVELOPMENT.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_assignment(
        database,
        assignment_id="assignment-continuation",
        state="acknowledged",
        created_at=AFTER_SETTLEMENT,
        work_claim_id=None,
    )

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{CONTINUATION_CLAIM_UNPROVEN}:assignment-continuation",
    )


def test_continuation_with_missing_claim_link_holds_with_zero_writes(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A continuation naming a ``work_claim_id`` for which no
    ``work_claims`` row exists at all fails CLOSED exactly like a null
    link -- never treated as "nothing to exclude"."""

    _seed_admitted_issue(database, state=IssueState.IN_DEVELOPMENT.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_assignment(
        database,
        assignment_id="assignment-continuation",
        state="acknowledged",
        created_at=AFTER_SETTLEMENT,
        work_claim_id="claim-ghost",
    )

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{CONTINUATION_CLAIM_UNPROVEN}:assignment-continuation",
    )


def test_continuation_with_closed_claim_link_holds_with_zero_writes(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A continuation's named claim exists but is already ``closed`` --
    an ``active``-state proof failure, not merely a missing row -- and
    must fail CLOSED identically."""

    _seed_admitted_issue(database, state=IssueState.IN_DEVELOPMENT.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(
        database, claim_id="claim-closed", state="closed", opened_at=BEFORE_SETTLEMENT
    )
    _seed_assignment(
        database,
        assignment_id="assignment-continuation",
        state="acknowledged",
        created_at=AFTER_SETTLEMENT,
        work_claim_id="claim-closed",
    )

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{CONTINUATION_CLAIM_UNPROVEN}:assignment-continuation",
    )


def test_continuation_with_mismatched_cell_claim_link_holds_with_zero_writes(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A continuation's named claim is active but bound to a DIFFERENT
    cell -- one of the identity fields the re-proof checks -- so bare
    issue-id-plus-state is never enough; settlement fails CLOSED."""

    _seed_admitted_issue(database, state=IssueState.IN_DEVELOPMENT.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(
        database,
        claim_id="claim-other-cell",
        cell_id="cell-9",
        opened_at=BEFORE_SETTLEMENT,
    )
    _seed_assignment(
        database,
        assignment_id="assignment-continuation",
        cell_id=CELL,
        state="acknowledged",
        created_at=AFTER_SETTLEMENT,
        work_claim_id="claim-other-cell",
    )

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{CONTINUATION_CLAIM_UNPROVEN}:assignment-continuation",
    )


def test_continuation_with_mismatched_issue_claim_link_holds_with_zero_writes(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A continuation's named claim is active, on the right cell, but
    bound to a DIFFERENT issue entirely -- proving the re-proof checks
    issue identity too, never inferring it from the assignment's own
    ``issue_id`` column alone."""

    _seed_admitted_issue(database, state=IssueState.IN_DEVELOPMENT.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(
        database,
        claim_id="claim-other-issue",
        issue_id="INFRA-OTHER",
        opened_at=BEFORE_SETTLEMENT,
    )
    _seed_assignment(
        database,
        assignment_id="assignment-continuation",
        state="acknowledged",
        created_at=AFTER_SETTLEMENT,
        work_claim_id="claim-other-issue",
    )

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{CONTINUATION_CLAIM_UNPROVEN}:assignment-continuation",
    )


def test_continuation_with_mismatched_project_claim_link_holds_with_zero_writes(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A continuation's named claim is active, on the right issue and
    cell, but bound to a DIFFERENT project entirely -- completing the
    mismatch matrix with the ``project_key`` identity field, never
    inferred from the connection's own single-project shape alone."""

    _seed_admitted_issue(database, state=IssueState.IN_DEVELOPMENT.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(
        database,
        claim_id="claim-other-project",
        project_key="other-project",
        opened_at=BEFORE_SETTLEMENT,
    )
    _seed_assignment(
        database,
        assignment_id="assignment-continuation",
        state="acknowledged",
        created_at=AFTER_SETTLEMENT,
        work_claim_id="claim-other-project",
    )

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{CONTINUATION_CLAIM_UNPROVEN}:assignment-continuation",
    )


def test_continuation_with_mismatched_role_claim_link_holds_with_zero_writes(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A continuation's named claim is active, on the right project,
    issue, and cell, but is a ``harness`` claim, not ``development`` --
    the re-proof checks role too, never assuming any active claim on
    the right cell must be the development one."""

    _seed_admitted_issue(database, state=IssueState.IN_DEVELOPMENT.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(
        database,
        claim_id="claim-harness-role",
        role="harness",
        opened_at=BEFORE_SETTLEMENT,
    )
    _seed_assignment(
        database,
        assignment_id="assignment-continuation",
        state="acknowledged",
        created_at=AFTER_SETTLEMENT,
        work_claim_id="claim-harness-role",
    )

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{CONTINUATION_CLAIM_UNPROVEN}:assignment-continuation",
    )


def test_continuation_with_mismatched_child_lane_claim_link_holds_with_zero_writes(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A continuation's named claim is active, on the right project,
    issue, cell, and role, but carries a NON-EMPTY child lane -- the
    re-proof requires the empty lane exactly, never any development
    claim on the right cell regardless of lane."""

    _seed_admitted_issue(database, state=IssueState.IN_DEVELOPMENT.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(
        database,
        claim_id="claim-child-lane",
        child_lane="child-1",
        opened_at=BEFORE_SETTLEMENT,
    )
    _seed_assignment(
        database,
        assignment_id="assignment-continuation",
        state="acknowledged",
        created_at=AFTER_SETTLEMENT,
        work_claim_id="claim-child-lane",
    )

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{CONTINUATION_CLAIM_UNPROVEN}:assignment-continuation",
    )


def test_settle_still_retires_a_same_epoch_assignment_republished_before_settlement(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A re-published assignment for the SAME candidate, live before
    settlement finished (``created_at < settled_at``), is the settled
    candidate's own epoch -- still retired, never mistaken for a
    continuation."""

    _seed_admitted_issue(database, state=IssueState.REVIEW.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(database, claim_id="claim-1", opened_at=BEFORE_SETTLEMENT)
    _seed_assignment(
        database,
        assignment_id="assignment-0",
        state="superseded",
        created_at=BEFORE_SETTLEMENT,
    )
    _seed_assignment(
        database,
        assignment_id="assignment-1",
        state="acknowledged",
        created_at=BEFORE_SETTLEMENT,
    )
    _seed_hold(database, assignment_id="assignment-1")

    result = _settle(database, events, assignments, claims)

    assert result.kind == "settled"
    assert result.retired_assignments == ("assignment-1",)
    assert result.closed_claims == ("claim-1",)
    assert result.released_holds == ("assignment-1",)
    assert result.continued_assignments == ()

    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'assignment-1'"
        )
        == "superseded"
    )


# =====================================================================
# 1c. INFRA-349 correction a4f98abd: an unreferenced (no assignment row
#     names it by ``work_claim_id``) active DEVELOPMENT claim is
#     associated to its owning epoch BY IDENTITY, never by comparing its
#     own ``opened_at`` to ``settled_at`` -- Sol's review of candidate
#     eb9e1f8 proved the prior fallback silently left such a claim
#     active forever whenever it happened to be opened after
#     settlement, even though it was the settled candidate's own claim.
# =====================================================================


def test_legacy_unreferenced_claim_closes_despite_later_opened_at(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """The exact Sol-evidenced defect: a legacy claim no assignment
    names by ``work_claim_id`` is uniquely associated, BY IDENTITY, to
    the one retiring assignment sharing its ``project_key``/
    ``issue_id``/``cell_id`` -- and is closed with it even though its
    own ``opened_at`` is STRICTLY AFTER ``settled_at``, which the prior
    fallback used to silently skip closing altogether."""

    _seed_admitted_issue(database, state=IssueState.REVIEW.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(database, claim_id="claim-1", opened_at=AFTER_SETTLEMENT)
    _seed_assignment(
        database,
        assignment_id="assignment-1",
        state="acknowledged",
        created_at=BEFORE_SETTLEMENT,
    )

    result = _settle(database, events, assignments, claims)

    assert result.kind == "settled"
    assert result.retired_assignments == ("assignment-1",)
    assert result.closed_claims == ("claim-1",)
    assert (
        database.scalar("SELECT state FROM work_claims WHERE claim_id = 'claim-1'")
        == "closed"
    )
    # The settlement event itself proves no active same-epoch claim was
    # left behind -- the exact production shape Sol's evidence showed
    # (``ownership.terminal_settled`` reporting ``closed_claims=[]``
    # while an active claim of this same issue remained).
    payload = _latest_event_payload(database, TERMINAL_SETTLED_EVENT)
    assert payload["closed_claims"] == ["claim-1"]
    assert (
        database.scalar(
            "SELECT count(*) FROM work_claims WHERE issue_id = ? AND state = 'active'",
            (ISSUE,),
        )
        == 0
    )


def test_legacy_unreferenced_claim_holds_with_zero_writes_when_unassociated(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A legacy claim no assignment names by ``work_claim_id``, AND no
    live assignment at all shares its ``cell_id``, cannot be associated
    to any epoch -- the WHOLE settlement fails CLOSED with zero writes
    rather than guessing, even though the claim's own ``opened_at`` is
    strictly AFTER ``settled_at`` (never itself grounds for treating the
    claim as some other epoch's problem)."""

    _seed_admitted_issue(database, state=IssueState.REVIEW.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(database, claim_id="claim-1", opened_at=AFTER_SETTLEMENT)

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{LEGACY_CLAIM_UNASSOCIATED}:claim-1",
    )


def test_legacy_unreferenced_claim_holds_with_zero_writes_when_ambiguous_between_epochs(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A legacy claim no assignment names by ``work_claim_id`` shares
    its ``cell_id`` with TWO DISTINCT retiring assignments -- an
    anomalous shape (an active ``work_claims`` row's own
    (``issue_id``, ``cell_id``, ``role``, ``child_lane``) is otherwise
    unique, so two live assignments simultaneously naming that same
    cell is itself already unusual), but one this identity association
    must still fail CLOSED on rather than pick either match arbitrarily:
    more than one candidate on the retiring side alone is exactly as
    unresolvable as a genuine cross-epoch conflict."""

    _seed_admitted_issue(database, state=IssueState.REVIEW.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_assignment(
        database,
        assignment_id="assignment-1",
        state="acknowledged",
        created_at=BEFORE_SETTLEMENT,
    )
    _seed_assignment(
        database,
        assignment_id="assignment-2",
        session_id="session-2",
        state="published",
        created_at=BEFORE_SETTLEMENT,
    )
    # The genuinely legacy, unreferenced claim on that SAME cell --
    # matched by BOTH retiring assignments above, so which one it
    # belongs to cannot be resolved by identity alone.
    _seed_claim(database, claim_id="claim-ambiguous", opened_at=AFTER_SETTLEMENT)

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{LEGACY_CLAIM_UNASSOCIATED}:claim-ambiguous",
    )


# =====================================================================
# 1d. Rework (Sol review of candidate bbea5c1, correction 69e54e2a,
#     packet 1, Critical): the ``legacy_claim_unassociated`` refusal
#     above ran ONLY when ``close_claims=True``. With
#     ``close_claims=False`` -- the exact mode ``reviews.py``'s
#     ``reconcile_terminal_ownership`` always uses -- an absent or
#     ambiguous association fell through to the pre-existing
#     bare-timestamp ``active_claim`` check instead, which silently let
#     the settlement proceed (``kind='settled'``) whenever the
#     unassociated claim's own ``opened_at`` happened to be AFTER
#     ``settled_at`` -- the same fail-open timestamp inference this
#     whole correction exists to remove, merely deferred to the other
#     ``close_claims`` branch. The refusal now applies in BOTH modes,
#     before either branch runs.
# =====================================================================


def test_legacy_unreferenced_claim_unassociated_holds_when_close_claims_false(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """The exact Sol reproduction: a done-shaped issue with one
    same-epoch retiring assignment, and a genuinely unreferenced legacy
    claim NO live assignment's ``cell_id`` matches at all, opened
    strictly AFTER ``settled_at``. ``close_claims=False`` must hold with
    zero writes exactly like ``close_claims=True`` -- never superseding
    the retiring assignment, never releasing its hold, and never
    leaving the unassociated claim's epoch unexplained behind a
    ``settled``/``already_settled`` verdict."""

    _seed_admitted_issue(database, state=IssueState.REVIEW.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(database, claim_id="claim-1", opened_at=AFTER_SETTLEMENT)

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{LEGACY_CLAIM_UNASSOCIATED}:claim-1",
        close_claims=False,
    )


def test_legacy_unreferenced_claim_ambiguous_holds_when_close_claims_false(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """The ambiguous shape (two retiring assignments sharing the
    unreferenced claim's ``cell_id``) through ``close_claims=False``:
    still holds ``legacy_claim_unassociated`` with zero writes, never
    the pre-existing bare-timestamp ``active_claim`` fallback."""

    _seed_admitted_issue(database, state=IssueState.REVIEW.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_assignment(
        database,
        assignment_id="assignment-1",
        state="acknowledged",
        created_at=BEFORE_SETTLEMENT,
    )
    _seed_assignment(
        database,
        assignment_id="assignment-2",
        session_id="session-2",
        state="published",
        created_at=BEFORE_SETTLEMENT,
    )
    _seed_claim(database, claim_id="claim-ambiguous", opened_at=AFTER_SETTLEMENT)

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{LEGACY_CLAIM_UNASSOCIATED}:claim-ambiguous",
        close_claims=False,
    )


def test_legacy_unreferenced_claim_holds_active_claim_when_close_claims_false(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """The conservative refusal above must never reintroduce a FALSE
    hold on a claim already proven, BY IDENTITY, to belong to the
    settled candidate's own retiring assignment: the same shape as
    ``test_legacy_unreferenced_claim_closes_despite_later_opened_at``
    (unique retiring association, ``opened_at`` strictly AFTER
    ``settled_at``), but through ``close_claims=False``. The claim is
    force-eligible regardless of ``opened_at``, so it still surfaces
    the ordinary ``active_claim`` hold -- not ``legacy_claim_
    unassociated`` (it WAS associated), and not a false ``settled``
    verdict either (``close_claims=False`` never closes anything, but
    an identity-proven same-epoch claim must still block Done)."""

    _seed_admitted_issue(database, state=IssueState.REVIEW.value)
    _seed_merged_settled(database, review_id="review-1", settled_at=SETTLED_AT)
    _seed_claim(database, claim_id="claim-1", opened_at=AFTER_SETTLEMENT)
    _seed_assignment(
        database,
        assignment_id="assignment-1",
        state="acknowledged",
        created_at=BEFORE_SETTLEMENT,
    )

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{ACTIVE_CLAIM}:claim-1",
        close_claims=False,
    )


# =====================================================================
# 2. Four merged issues on one shared lead session: settling one issue
#    touches only that issue's rows.
# =====================================================================


def test_settle_touches_only_the_settling_issue_on_a_shared_session(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    shared_session = "session-shared"
    for letter in "ABCD":
        issue_id = f"INFRA-{letter}"
        _seed_admitted_issue(database, issue_id=issue_id)
        _seed_merged_settled(database, review_id=f"review-{letter}", issue_id=issue_id)
        _seed_claim(
            database,
            claim_id=f"claim-{letter}",
            issue_id=issue_id,
            cell_id=f"cell-{letter}",
        )
        _seed_assignment(
            database,
            assignment_id=f"assignment-{letter}",
            issue_id=issue_id,
            session_id=shared_session,
            cell_id=f"cell-{letter}",
            state="acknowledged",
        )

    result = _settle(
        database, events, assignments, claims, issue_id="INFRA-A", review_id="review-A"
    )

    assert result.kind == "settled"
    assert result.closed_claims == ("claim-A",)
    assert result.retired_assignments == ("assignment-A",)

    assert (
        database.scalar("SELECT state FROM work_claims WHERE claim_id = 'claim-A'")
        == "closed"
    )
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'assignment-A'"
        )
        == "superseded"
    )
    for letter in "BCD":
        assert (
            database.scalar(
                f"SELECT state FROM work_claims WHERE claim_id = 'claim-{letter}'"
            )
            == "active"
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_assignments "
                f"WHERE assignment_id = 'assignment-{letter}'"
            )
            == "acknowledged"
        )


# =====================================================================
# 3. owned_child scoping: child-specific attribution by tool_use_id
#    binding (Sol correction 508046b3, packet C02), not session
#    membership.
# =====================================================================


def test_unrelated_started_child_on_shared_session_does_not_block(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_assignment(database)

    shared_session = "session-elsewhere"
    _seed_child(database, session_id=shared_session, child_id="child-unrelated")
    _seed_packet(
        database,
        packet_id="packet-other-issue",
        issue_id="INFRA-OTHER",
        session_id=shared_session,
        state="reserved",
    )

    result = _settle(database, events, assignments, claims)

    assert result.kind == "settled"
    assert result.reason is None
    assert result.retired_assignments == ("assignment-1",)


def test_owned_child_holds_when_session_packet_is_for_this_issue(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """Sol correction 8e5d1413 (required test 1): the lifecycle
    ``agent_id`` and the invocation ``tool_use_id`` are distinct
    namespaces, bound only through an evidenced
    ``lead_child_invocations`` row -- proves the resulting child is
    attributed to its owning issue in the finalizer."""

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_assignment(database)

    shared_session = "session-elsewhere"
    _seed_child(database, session_id=shared_session, child_id="agent-1")
    _seed_packet(
        database,
        packet_id="packet-owned",
        issue_id=ISSUE,
        session_id=shared_session,
        state="reserved",
        tool_use_id="toolu_123",
    )
    _seed_invocation(
        database, session_id=shared_session, child_id="agent-1", tool_use_id="toolu_123"
    )

    _assert_zero_writes_hold(
        database, events, assignments, claims, f"{OWNED_CHILD}:agent-1"
    )
    assert (
        database.scalar("SELECT state FROM work_claims WHERE claim_id = 'claim-1'")
        == "active"
    )
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'assignment-1'"
        )
        == "published"
    )


def test_owned_child_never_attributed_by_session_alone_falls_back_to_nonterminal_packet(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """Sol 8e5d1413 / 508046b3 packet C02's binding rule: session
    membership alone proves nothing. Issue A's own packet on shared
    session S is still unspawned (``planned``, ``tool_use_id`` NULL); a
    DIFFERENT issue's packet on the SAME session S is bound, through an
    evidenced invocation row, to agent-b. Settling A must never
    attribute B's known child as A's own -- it holds on its OWN
    nonterminal packet instead -- and settling B holds on exactly its
    own bound child."""

    issue_a = ISSUE
    issue_b = "INFRA-B"
    shared_session = "session-shared-ab"

    _seed_admitted_issue(database, issue_id=issue_a)
    _seed_merged_settled(database, review_id="review-a", issue_id=issue_a)
    _seed_claim(database, claim_id="claim-a", issue_id=issue_a)
    _seed_assignment(database, assignment_id="assignment-a", issue_id=issue_a)

    _seed_admitted_issue(database, issue_id=issue_b)
    _seed_merged_settled(database, review_id="review-b", issue_id=issue_b)
    _seed_claim(database, claim_id="claim-b", issue_id=issue_b)
    _seed_assignment(database, assignment_id="assignment-b", issue_id=issue_b)

    _seed_child(database, session_id=shared_session, child_id="agent-b")
    _seed_packet(
        database,
        packet_id="packet-a-unspawned",
        issue_id=issue_a,
        session_id=shared_session,
        state="planned",
        tool_use_id=None,
    )
    _seed_packet(
        database,
        packet_id="packet-b-bound",
        issue_id=issue_b,
        session_id=shared_session,
        state="reserved",
        tool_use_id="toolu_b",
    )
    _seed_invocation(
        database, session_id=shared_session, child_id="agent-b", tool_use_id="toolu_b"
    )

    result_a = _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{NONTERMINAL_PACKET}:packet-a-unspawned",
        issue_id=issue_a,
        review_id="review-a",
    )
    assert result_a.reason != f"{OWNED_CHILD}:agent-b"

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{OWNED_CHILD}:agent-b",
        issue_id=issue_b,
        review_id="review-b",
    )


def test_owned_child_attributes_each_issue_to_its_own_distinct_bound_child(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """Sol 8e5d1413's required test 2: two issues share a session with
    distinct invocation and lifecycle ids -- each with its own started
    child bound, through its OWN evidenced ``lead_child_invocations``
    row, to its own packet on the SAME shared session: settling one
    never reports the other's child."""

    issue_a = ISSUE
    issue_b = "INFRA-B"
    shared_session = "session-shared-distinct"

    seeds = (
        {
            "issue_id": issue_a,
            "review_id": "review-a",
            "claim_id": "claim-a",
            "assignment_id": "assignment-a",
            "child_id": "agent-a",
            "packet_id": "packet-a",
            "toolu": "toolu-a",
        },
        {
            "issue_id": issue_b,
            "review_id": "review-b",
            "claim_id": "claim-b",
            "assignment_id": "assignment-b",
            "child_id": "agent-b",
            "packet_id": "packet-b",
            "toolu": "toolu-b",
        },
    )
    for seed in seeds:
        issue_id = seed["issue_id"]
        review_id = seed["review_id"]
        claim_id = seed["claim_id"]
        assignment_id = seed["assignment_id"]
        child_id = seed["child_id"]
        packet_id = seed["packet_id"]
        toolu = seed["toolu"]
        _seed_admitted_issue(database, issue_id=issue_id)
        _seed_merged_settled(database, review_id=review_id, issue_id=issue_id)
        _seed_claim(database, claim_id=claim_id, issue_id=issue_id)
        _seed_assignment(database, assignment_id=assignment_id, issue_id=issue_id)
        _seed_child(database, session_id=shared_session, child_id=child_id)
        _seed_packet(
            database,
            packet_id=packet_id,
            issue_id=issue_id,
            session_id=shared_session,
            state="reserved",
            tool_use_id=toolu,
        )
        _seed_invocation(
            database,
            session_id=shared_session,
            child_id=child_id,
            tool_use_id=toolu,
        )

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{OWNED_CHILD}:agent-a",
        issue_id=issue_a,
        review_id="review-a",
    )
    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{OWNED_CHILD}:agent-b",
        issue_id=issue_b,
        review_id="review-b",
    )


def test_owned_child_with_no_binding_and_no_same_issue_packet_settles(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A started child on the shared session with NO
    ``lead_child_invocations`` row at all (genuinely UNBOUND, never an
    artificial non-equal id), and no same-issue packet at all, is
    nobody's attributed obligation: the issue settles."""

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_assignment(database)

    _seed_child(
        database, session_id="session-elsewhere", child_id="agent-unbound"
    )

    result = _settle(database, events, assignments, claims)

    assert result.kind == "settled"
    assert result.reason is None
    assert result.retired_assignments == ("assignment-1",)


def test_ambiguous_child_holds_with_ambiguous_child_reason(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """Sol 8e5d1413's required "missing or ambiguous ... evidence" test:
    agent-1 carries two distinct invocation rows (toolu_1, toolu_2) in
    the same session; toolu_2 is this issue's own reserved packet. The
    binding is AMBIGUOUS, but since one candidate matches this issue's
    nonterminal packet, settlement fails CLOSED: it holds on
    ``ambiguous_child:agent-1``, never a clean ``owned_child`` guess and
    never a silent settle."""

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_assignment(database)

    shared_session = "session-elsewhere"
    _seed_child(database, session_id=shared_session, child_id="agent-1")
    _seed_packet(
        database,
        packet_id="packet-ambiguous",
        issue_id=ISSUE,
        session_id=shared_session,
        state="reserved",
        tool_use_id="toolu_2",
    )
    _seed_invocation(
        database, session_id=shared_session, child_id="agent-1", tool_use_id="toolu_1"
    )
    _seed_invocation(
        database, session_id=shared_session, child_id="agent-1", tool_use_id="toolu_2"
    )

    _assert_zero_writes_hold(
        database, events, assignments, claims, f"{AMBIGUOUS_CHILD}:agent-1"
    )


def test_ambiguous_child_not_matching_this_issue_settles(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """The mirror case: agent-1 is ambiguously bound to toolu_1/toolu_2,
    but neither candidate names one of this issue's nonterminal
    packets -- the ambiguity belongs to some other (or no) issue, so
    this issue settles cleanly."""

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_assignment(database)

    shared_session = "session-elsewhere"
    _seed_child(database, session_id=shared_session, child_id="agent-1")
    _seed_invocation(
        database, session_id=shared_session, child_id="agent-1", tool_use_id="toolu_1"
    )
    _seed_invocation(
        database, session_id=shared_session, child_id="agent-1", tool_use_id="toolu_2"
    )

    result = _settle(database, events, assignments, claims)

    assert result.kind == "settled"
    assert result.reason is None
    assert result.retired_assignments == ("assignment-1",)


def test_owned_child_not_attributed_when_invocation_token_reused_in_foreign_session(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """Sol correction 6fab3b62: the match is on the (session, invocation)
    PAIR, never the invocation id alone. Issue A has a reserved packet
    on session S-A carrying ``tool_use_id=toolu_x``; agent-B is started
    on a DIFFERENT session S-B and evidenced-bound to that SAME
    ``toolu_x`` value there. The old flat-``tool_use_id`` set matched
    across sessions and reported ``owned_child:agent-b``; the
    session-scoped match must not: A holds on its own
    ``nonterminal_packet`` only, never ``owned_child``/``ambiguous_child``
    for agent-b, and settlement performs zero writes."""

    session_a = "session-a"
    session_b = "session-b"

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_assignment(database, session_id=session_a)

    _seed_packet(
        database,
        packet_id="packet-a",
        issue_id=ISSUE,
        session_id=session_a,
        state="reserved",
        tool_use_id="toolu_x",
    )
    _seed_child(database, session_id=session_b, child_id="agent-b")
    _seed_invocation(
        database, session_id=session_b, child_id="agent-b", tool_use_id="toolu_x"
    )

    result = _assert_zero_writes_hold(
        database, events, assignments, claims, f"{NONTERMINAL_PACKET}:packet-a"
    )
    assert result.reason != f"{OWNED_CHILD}:agent-b"
    assert result.reason != f"{AMBIGUOUS_CHILD}:agent-b"


def test_owned_child_not_attributed_across_sessions_with_assignment_history_in_both(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """Sol 6fab3b62's required "assignment history in both sessions"
    test: issue A carries a SUPERSEDED assignment on S-B (an earlier
    epoch) and its currently ACKNOWLEDGED assignment on S-A. A's
    reserved packet is on S-A (``toolu_x``); agent-B is started and
    evidenced-bound to that SAME ``toolu_x`` token on S-B. Having once
    held an assignment on S-B must not let A inherit B's child there:
    A still holds only on its own reserved packet."""

    session_a = "session-a"
    session_b = "session-b"

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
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
        issue_id=ISSUE,
        session_id=session_a,
        state="reserved",
        tool_use_id="toolu_x",
    )
    _seed_child(database, session_id=session_b, child_id="agent-b")
    _seed_invocation(
        database, session_id=session_b, child_id="agent-b", tool_use_id="toolu_x"
    )

    result = _assert_zero_writes_hold(
        database, events, assignments, claims, f"{NONTERMINAL_PACKET}:packet-a"
    )
    assert result.reason != f"{OWNED_CHILD}:agent-b"


def test_ambiguous_child_candidates_in_a_foreign_session_never_count(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """The ambiguous-binding mirror of the cross-session case: agent-1
    is started on S-B and ambiguously bound (two distinct invocation
    rows) to ``toolu_1``/``toolu_2`` there; this issue's own reserved
    packet on S-A carries ``toolu_2``. The candidate id matches, but its
    session (S-B) does not equal the packet's session (S-A), so the
    pair never matches: settlement is clean, never
    ``ambiguous_child:agent-1``."""

    session_a = "session-a"
    session_b = "session-b"

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_assignment(database, session_id=session_a)

    _seed_packet(
        database,
        packet_id="packet-a",
        issue_id=ISSUE,
        session_id=session_a,
        state="reserved",
        tool_use_id="toolu_2",
    )
    _seed_child(database, session_id=session_b, child_id="agent-1")
    _seed_invocation(
        database, session_id=session_b, child_id="agent-1", tool_use_id="toolu_1"
    )
    _seed_invocation(
        database, session_id=session_b, child_id="agent-1", tool_use_id="toolu_2"
    )

    result = _assert_zero_writes_hold(
        database, events, assignments, claims, f"{NONTERMINAL_PACKET}:packet-a"
    )
    assert result.reason != f"{AMBIGUOUS_CHILD}:agent-1"


# =====================================================================
# 4. Holds with zero writes.
# =====================================================================


def test_holds_with_no_merged_review(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database)
    _seed_claim(database)
    _assert_zero_writes_hold(database, events, assignments, claims, NO_SETTLED_MERGE)


@pytest.mark.parametrize("settlement_state", ["merged", "recorded"])
def test_holds_when_settlement_is_not_settled(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
    settlement_state: str,
) -> None:
    _seed_admitted_issue(database)
    _seed_review(database, review_id="review-1")
    _seed_settlement(database, settlement_id="review-1", state=settlement_state)
    _seed_claim(database)
    _assert_zero_writes_hold(database, events, assignments, claims, NO_SETTLED_MERGE)


def test_holds_on_pending_acceptance_gate(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_acceptance_gate(database)
    _assert_zero_writes_hold(database, events, assignments, claims, ACCEPTANCE_PENDING)


def test_holds_on_nonterminal_review(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database)
    _seed_merged_settled(database, review_id="review-1")
    _seed_claim(database)
    _seed_review(database, review_id="review-2", state="approved", merge_sha=None)
    _assert_zero_writes_hold(
        database, events, assignments, claims, f"{NONTERMINAL_REVIEW}:review-2"
    )


def test_holds_on_pending_correction(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_correction(database, correction_id="correction-1")
    _assert_zero_writes_hold(
        database, events, assignments, claims, f"{PENDING_CORRECTION}:correction-1"
    )


def test_holds_on_reserved_packet_without_started_child(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_packet(database, packet_id="packet-1", state="reserved")
    _assert_zero_writes_hold(
        database, events, assignments, claims, f"{NONTERMINAL_PACKET}:packet-1"
    )


def test_holds_on_a_running_work_node_other_than_the_issues_own(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """INFRA-454: the issue's own node never holds (see the next test),
    but a second active node of the same issue still does. Two unbound
    nodes are ambiguous, so neither one is the own node and the first
    one holds."""

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_work_node(database, node_id="node-1", state="running")
    _seed_work_node(database, node_id="node-2", state="running")
    _assert_zero_writes_hold(
        database, events, assignments, claims, f"{WORK_NODE_ACTIVE}:node-1"
    )


def test_the_issues_own_running_node_does_not_hold(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """INFRA-454: this is the shape that stranded 49 of 53 settled merges
    between INFRA-408 and 2026-09-22 (for example INFRA-445,
    ``roadmap:ao-445``): the issue's one node is ``running`` and
    unbound, so the issue's own Done write completes it. The finalizer
    retires the assignment and claim instead of holding on it."""

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_assignment(database, work_claim_id="claim-1")
    _seed_work_node(database, node_id="node-1", state="running")

    result = _settle(database, events, assignments, claims)

    assert result.kind == "settled"
    assert result.closed_claims == ("claim-1",)
    assert result.retired_assignments == ("assignment-1",)
    # The finalizer does not write the node; the Done write completes it.
    assert (
        database.scalar("SELECT state FROM work_nodes WHERE node_id = 'node-1'")
        == "running"
    )


def test_holds_on_active_claim_when_close_claims_is_false(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """The generic, non-legacy shape: a plain ``harness``-role claim
    (outside the development/empty-lane identity association entirely
    -- see section 1c/1d above) opened at-or-before settlement still
    blocks ``close_claims=False`` through the ordinary bare-timestamp
    ``active_claim`` check. A ``development``/empty-lane claim with no
    live assignment at all instead hits ``legacy_claim_unassociated``
    first (section 1d)."""

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database, claim_id="claim-1", role="harness")
    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{ACTIVE_CLAIM}:claim-1",
        close_claims=False,
    )


# =====================================================================
# 5. Legacy shape (INFRA-314-like), close_claims=False.
# =====================================================================


def test_settle_legacy_shape_with_close_claims_false(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database, state=IssueState.DONE.value)
    _seed_merged_settled(database, review_id="review-1")
    _seed_claim(database, claim_id="claim-1", state="closed")
    _seed_assignment(database, assignment_id="assignment-1", state="published")
    _seed_hold(database, assignment_id="assignment-1")

    result = _settle(database, events, assignments, claims, close_claims=False)

    assert result.kind == "settled"
    assert result.closed_claims == ()
    assert result.retired_assignments == ("assignment-1",)
    assert result.released_holds == ("assignment-1",)

    assert (
        database.scalar("SELECT state FROM work_claims WHERE claim_id = 'claim-1'")
        == "closed"
    )
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'assignment-1'"
        )
        == "superseded"
    )
    assert (
        database.scalar(
            "SELECT released_at FROM assignment_replay_holds "
            "WHERE assignment_id = 'assignment-1'"
        )
        is not None
    )
    assert _event_count(database, TERMINAL_SETTLED_EVENT) == 1

    replay = _settle(database, events, assignments, claims, close_claims=False)

    assert replay.kind == "already_settled"
    assert _event_count(database, TERMINAL_SETTLED_EVENT) == 1


def test_settle_releases_a_prior_epoch_hold_on_an_already_superseded_packet(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """Live shape (INFRA-302 at generation 30): an EARLIER assignment epoch
    was already superseded by the ordinary lifecycle, but its replay hold
    was never released; the current epoch is acknowledged. Terminal
    settlement releases EVERY unreleased hold on this issue's packets --
    the retired epoch's and the stale prior one's -- without a successor,
    and touches no other issue's hold."""

    _seed_admitted_issue(database, state=IssueState.REVIEW.value)
    _seed_merged_settled(database, review_id="review-1")
    _seed_claim(database, claim_id="claim-1", state="active")
    _seed_assignment(database, assignment_id="epoch-0", state="superseded")
    _seed_hold(database, assignment_id="epoch-0")
    _seed_assignment(database, assignment_id="epoch-1", state="acknowledged")
    _seed_admitted_issue(database, issue_id="OTHER-1", state=IssueState.DONE.value)
    _seed_assignment(database, assignment_id="other-1", issue_id="OTHER-1")
    _seed_hold(database, assignment_id="other-1", issue_id="OTHER-1")

    result = _settle(database, events, assignments, claims)

    assert result.kind == "settled"
    assert result.retired_assignments == ("epoch-1",)
    assert result.released_holds == ("epoch-0",)
    assert (
        database.scalar(
            "SELECT count(*) FROM assignment_replay_holds "
            "WHERE assignment_id IN ('epoch-0', 'epoch-1') AND released_at IS NULL"
        )
        == 0
    )
    assert (
        database.scalar(
            "SELECT successor_assignment_id FROM assignment_replay_holds "
            "WHERE assignment_id = 'epoch-0'"
        )
        is None
    )
    assert (
        database.scalar(
            "SELECT released_at FROM assignment_replay_holds "
            "WHERE assignment_id = 'other-1'"
        )
        is None
    )
    assert _settle(database, events, assignments, claims).kind == "already_settled"


# =====================================================================
# 6. CAS loss.
# =====================================================================


def test_retire_terminal_in_on_already_superseded_row_returns_false(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
) -> None:
    _seed_assignment(database, assignment_id="assignment-1", state="superseded")

    with database.transaction() as connection:
        result = assignments.retire_terminal_in(
            connection,
            "assignment-1",
            issue_id=ISSUE,
            reason="terminal:merged:review-1",
        )

    assert result is False
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'assignment-1'"
        )
        == "superseded"
    )
    assert _event_count(database, "assignment.retired_terminal") == 0


def test_retire_terminal_in_rejects_the_wrong_issue_id(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
) -> None:
    _seed_assignment(database, assignment_id="assignment-1", state="published")

    with database.transaction() as connection:
        result = assignments.retire_terminal_in(
            connection,
            "assignment-1",
            issue_id="INFRA-WRONG",
            reason="terminal:merged:review-1",
        )

    assert result is False
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'assignment-1'"
        )
        == "published"
    )
    assert _event_count(database, "assignment.retired_terminal") == 0


def test_settle_is_already_settled_when_assignment_raced_to_superseded(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database)
    _seed_merged_settled(database, review_id="review-1")
    # Simulates another writer having already superseded this issue's
    # assignment (e.g. a fresh dispatch epoch) before this call ever
    # reads it -- no active claim exists, so terminal truth is proven,
    # every hold check passes, and there is nothing left to retire.
    _seed_assignment(database, assignment_id="assignment-1", state="superseded")

    result = _settle(database, events, assignments, claims)

    assert result.kind == "already_settled"
    assert result.review_id == "review-1"
    assert result.retired_assignments == ()
    assert result.closed_claims == ()
    assert result.released_holds == ()
    assert _event_count(database, TERMINAL_SETTLED_EVENT) == 0

    # A further replay never double-journals either.
    replay = _settle(database, events, assignments, claims)
    assert replay.kind == "already_settled"
    assert _event_count(database, TERMINAL_SETTLED_EVENT) == 0


# =====================================================================
# 7. Contradictory settlement (Sol correction 508046b3, packet C01): a
#    settled settlement row exists but does not prove this review's
#    own merge identity -- fails CLOSED, distinct from the harmless
#    absence `no_settled_merge` reports.
# =====================================================================


def test_holds_with_no_settlement_row_at_all_reports_no_settled_merge(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """A genuinely merged review with NO ``merge_settlements`` row at
    all (never even attempted) is the harmless-absence shape, never a
    contradiction."""

    _seed_admitted_issue(database)
    _seed_review(database, review_id="review-1")
    _seed_claim(database)
    _assert_zero_writes_hold(database, events, assignments, claims, NO_SETTLED_MERGE)


@pytest.mark.parametrize(
    "settlement_merge_sha",
    [None, "", "e" * 40],
    ids=["null_merge_sha", "empty_merge_sha", "mismatched_merge_sha"],
)
def test_holds_on_contradictory_settlement_merge_sha(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
    settlement_merge_sha: str | None,
) -> None:
    _seed_admitted_issue(database)
    _seed_review(database, review_id="review-1")
    _seed_settlement(
        database, settlement_id="review-1", merge_sha=settlement_merge_sha
    )
    _seed_claim(database, claim_id="claim-1")
    _seed_assignment(database, assignment_id="assignment-1", state="published")
    _seed_hold(database, assignment_id="assignment-1")

    _assert_zero_writes_hold(
        database, events, assignments, claims, f"{CONTRADICTORY_SETTLEMENT}:review-1"
    )
    assert (
        database.scalar("SELECT state FROM work_claims WHERE claim_id = 'claim-1'")
        == "active"
    )
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'assignment-1'"
        )
        == "published"
    )
    assert (
        database.scalar(
            "SELECT released_at FROM assignment_replay_holds "
            "WHERE assignment_id = 'assignment-1'"
        )
        is None
    )


def test_holds_on_contradictory_settlement_mismatched_project(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database)
    _seed_review(database, review_id="review-1")
    _seed_settlement(database, settlement_id="review-1", project_key="other-project")
    _seed_claim(database)
    _assert_zero_writes_hold(
        database, events, assignments, claims, f"{CONTRADICTORY_SETTLEMENT}:review-1"
    )


def test_holds_on_contradictory_settlement_mismatched_issue(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database)
    _seed_review(database, review_id="review-1")
    _seed_settlement(database, settlement_id="review-1", issue_id="INFRA-WRONG")
    _seed_claim(database)
    _assert_zero_writes_hold(
        database, events, assignments, claims, f"{CONTRADICTORY_SETTLEMENT}:review-1"
    )


def test_holds_on_contradictory_settlement_mismatched_candidate_sha(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    _seed_admitted_issue(database)
    _seed_review(database, review_id="review-1")
    _seed_settlement(database, settlement_id="review-1", candidate_sha="c" * 40)
    _seed_claim(database)
    _assert_zero_writes_hold(
        database, events, assignments, claims, f"{CONTRADICTORY_SETTLEMENT}:review-1"
    )


# =====================================================================
# 8. Read-only helpers: projection_drift_issues, terminal_residue_issues,
#    contradictory_settlements.
# =====================================================================


def test_projection_drift_issues_excludes_done_qa_pma_and_pending_acceptance(
    database: Database,
) -> None:
    _seed_admitted_issue(
        database, issue_id="INFRA-DRIFT", state=IssueState.REVIEW.value
    )
    _seed_merged_settled(database, review_id="review-drift", issue_id="INFRA-DRIFT")

    _seed_admitted_issue(database, issue_id="INFRA-DONE", state=IssueState.DONE.value)
    _seed_merged_settled(database, review_id="review-done", issue_id="INFRA-DONE")

    _seed_admitted_issue(
        database, issue_id="INFRA-PMA", state=IssueState.POST_MERGE_ACCEPTANCE.value
    )
    _seed_merged_settled(database, review_id="review-pma", issue_id="INFRA-PMA")

    _seed_admitted_issue(database, issue_id="INFRA-QA", state=IssueState.QA.value)
    _seed_merged_settled(database, review_id="review-qa", issue_id="INFRA-QA")

    _seed_admitted_issue(
        database, issue_id="INFRA-PENDING", state=IssueState.REVIEW.value
    )
    _seed_merged_settled(database, review_id="review-pending", issue_id="INFRA-PENDING")
    _seed_acceptance_gate(database, issue_id="INFRA-PENDING")

    drift = projection_drift_issues(database, project_key=PROJECT)

    assert [item.issue_id for item in drift] == ["INFRA-DRIFT"]
    assert isinstance(drift[0], ProjectionDrift)
    assert drift[0].project_key == PROJECT
    assert drift[0].admitted_state == IssueState.REVIEW.value
    assert drift[0].review_id == "review-drift"
    assert drift[0].merge_sha == MERGE_SHA


def test_terminal_residue_issues_returns_legacy_shape_and_excludes_clean_done(
    database: Database,
) -> None:
    _seed_admitted_issue(database, issue_id="INFRA-LEGACY", state=IssueState.DONE.value)
    _seed_assignment(
        database,
        assignment_id="assignment-legacy",
        issue_id="INFRA-LEGACY",
        state="published",
    )
    _seed_hold(
        database, assignment_id="assignment-legacy", issue_id="INFRA-LEGACY"
    )

    _seed_admitted_issue(
        database, issue_id="INFRA-CLEAN-DONE", state=IssueState.DONE.value
    )

    residue = terminal_residue_issues(database, project_key=PROJECT)

    assert residue == ("INFRA-LEGACY",)


def test_projection_drift_issues_excludes_a_contradictory_settlement(
    database: Database,
) -> None:
    """A settled settlement that CONTRADICTS its review is an
    operator-visible inconsistency, not drift -- it must never appear
    in :func:`projection_drift_issues` (see
    :func:`contradictory_settlements` instead)."""

    _seed_admitted_issue(
        database, issue_id="INFRA-CONTRADICTORY", state=IssueState.REVIEW.value
    )
    _seed_review(
        database, review_id="review-contradictory", issue_id="INFRA-CONTRADICTORY"
    )
    _seed_settlement(
        database,
        settlement_id="review-contradictory",
        issue_id="INFRA-CONTRADICTORY",
        candidate_sha="mismatched-sha",
    )

    drift = projection_drift_issues(database, project_key=PROJECT)

    assert "INFRA-CONTRADICTORY" not in [item.issue_id for item in drift]


def test_contradictory_settlements_reports_only_mismatched_rows(
    database: Database,
) -> None:
    _seed_admitted_issue(
        database, issue_id="INFRA-CONTRADICTORY", state=IssueState.REVIEW.value
    )
    _seed_review(
        database, review_id="review-contradictory", issue_id="INFRA-CONTRADICTORY"
    )
    _seed_settlement(
        database,
        settlement_id="review-contradictory",
        issue_id="INFRA-CONTRADICTORY",
        merge_sha=None,
    )

    _seed_admitted_issue(
        database, issue_id="INFRA-MATCHING", state=IssueState.REVIEW.value
    )
    _seed_merged_settled(
        database, review_id="review-matching", issue_id="INFRA-MATCHING"
    )

    reported = contradictory_settlements(database, project_key=PROJECT)

    assert reported == ("INFRA-CONTRADICTORY",)


def test_held_reasons_vocabulary_is_complete() -> None:
    assert set(HELD_REASONS) == {
        NO_SETTLED_MERGE,
        REVIEW_CUSTODY_ACTIVE,
        CONTRADICTORY_SETTLEMENT,
        ACCEPTANCE_PENDING,
        NONTERMINAL_REVIEW,
        PENDING_CORRECTION,
        OWNED_CHILD,
        AMBIGUOUS_CHILD,
        NONTERMINAL_PACKET,
        WORK_NODE_ACTIVE,
        CONTINUATION_CLAIM_UNPROVEN,
        ACTIVE_CLAIM,
        LEGACY_CLAIM_UNASSOCIATED,
    }


# =====================================================================
# Review-custody fence (INFRA-361, Sol correction 0d222b2c packet 2)
# =====================================================================


def _seed_custody(
    database: Database,
    *,
    issue_id: str = ISSUE,
    event_id: str = "evt-custody-1",
    candidate_sha: str = "c" * 40,
    wake_state: str | None = "delivered",
    verdict_state: str | None = "submitted",
) -> None:
    """The exact durable custody facts ``review_custody`` reads."""

    if wake_state is not None:
        database.execute(
            "INSERT INTO wake_deliveries(project_key, event_id, status, "
            "issue_id, candidate_sha, base_sha, branch, manifest_path, "
            "manifest_digest, manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, attempts, created_at, "
            "updated_at) VALUES (?, ?, 'FABLE_READY', ?, ?, ?, ?, ?, ?, 1, 1, "
            "1, 1, 1, ?, 0, ?, ?)",
            (
                PROJECT,
                event_id,
                issue_id,
                candidate_sha,
                "b" * 40,
                "feature/x",
                f"/tmp/{event_id}.json",
                "d" * 64,
                wake_state,
                STAMP,
                STAMP,
            ),
        )
    if verdict_state is not None:
        database.execute(
            "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
            "candidate_sha, reviewed_thread_id, reviewed_generation, "
            "verdict_json, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'thr_legacy', 1, '{}', ?, ?, ?)",
            (
                event_id,
                PROJECT,
                issue_id,
                candidate_sha,
                verdict_state,
                STAMP,
                STAMP,
            ),
        )


def test_holds_while_the_current_candidate_is_in_review_custody(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """INFRA-361: retiring ownership while the issue's current candidate
    is still held by a delivered wake and an unsettled submitted verdict
    is exactly what stranded INFRA-284. It now holds, naming the wake
    event, with zero writes."""

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_custody(database)

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{REVIEW_CUSTODY_ACTIVE}:evt-custody-1",
    )


def test_a_submitted_verdict_alone_holds_ownership_finalization(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """Either durable fact alone is custody: here the wake is already
    terminal but the verdict's outcome is still undecided."""

    _seed_admitted_issue(database)
    _seed_merged_settled(database)
    _seed_claim(database)
    _seed_custody(database, wake_state="completed", verdict_state="submitted")

    _assert_zero_writes_hold(
        database,
        events,
        assignments,
        claims,
        f"{REVIEW_CUSTODY_ACTIVE}:evt-custody-1",
    )


def test_custody_for_the_settlement_this_retirement_belongs_to_is_exempt(
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
) -> None:
    """The approval path retires ownership while its OWN verdict row is
    still ``submitted`` and its own wake still ``admitted``. A candidate
    whose own review is already durably merged at exactly that sha never
    fences the settlement it belongs to."""

    _seed_admitted_issue(database)
    _seed_merged_settled(database, review_id=f"review:{PROJECT}:evt-own")
    merged = database.execute(
        "SELECT reviewed_sha FROM reviews WHERE review_id = ?",
        (f"review:{PROJECT}:evt-own",),
    ).fetchone()
    _seed_claim(database)
    _seed_custody(
        database,
        event_id="evt-own",
        candidate_sha=str(merged["reviewed_sha"]),
        wake_state="admitted",
        verdict_state="submitted",
    )

    result = _settle(database, events, assignments, claims)

    # It may still hold for some OTHER reason in this minimal fixture --
    # what matters is that review custody is not one of them.
    assert not result.reason.startswith(REVIEW_CUSTODY_ACTIVE), result.reason
