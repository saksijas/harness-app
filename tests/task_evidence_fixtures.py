"""Schema-shaped fixtures for the INFRA-354 task evidence tests.

Every helper writes one row into the REAL migrated table its owner writes,
with distinct linked identities and ISO-8601 Date-bearing fields, so the
read model is exercised against the exact columns production reads --
never a mock that could hide a missing id or field. Journal events go
through the real :class:`EventStore`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

PROJECT = "ao-demo"
REPO = "acme/harness"
BASE = datetime(2026, 9, 23, 7, 0, tzinfo=UTC)
PACKAGE_HASH = "a1" * 32
CELL = "cell-7f3e2a1c"
SESSION = "sess-51b9c0d4"


def at(minutes: float) -> str:
    return (BASE + timedelta(minutes=minutes)).isoformat()


@dataclass
class Trace:
    """The ids of one written delivery trace."""

    issue_id: str
    assignment_id: str
    claim_id: str
    lease_id: str
    first_sha: str
    second_sha: str
    first_event: str
    second_event: str
    first_review: str
    second_review: str
    correction_id: str
    merge_sha: str


def insert(db: Database, table: str, **values: object) -> None:
    columns = ", ".join(values)
    marks = ", ".join("?" * len(values))
    with db.transaction() as connection:
        connection.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values())
        )


def event(
    db: Database,
    event_type: str,
    aggregate_type: str,
    aggregate_id: str,
    *,
    actor: str = "orchestrator",
    payload: dict | None = None,
) -> None:
    store = EventStore(db)
    with db.transaction() as connection:
        store.append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type=aggregate_type,
                aggregate_id=aggregate_id,
                payload=payload or {},
                actor=actor,
            ),
        )


def package(db: Database, content_hash: str = PACKAGE_HASH) -> None:
    insert(
        db,
        "role_package_snapshots",
        content_hash=content_hash,
        package_id="project-implementer-v1",
        role="implementer",
        canonical_json=json.dumps(
            {
                "binding": {
                    "runtime": "claude-code",
                    "model": "opus",
                    "max_slices": 6,
                },
                "role": "implementer",
            }
        ),
        created_at=at(-60),
    )


def cell(
    db: Database,
    cell_id: str = CELL,
    session_id: str = SESSION,
    *,
    state: str = "active",
    generation: int = 3,
) -> None:
    insert(
        db,
        "project_cells",
        cell_id=cell_id,
        project_key=PROJECT,
        state=state,
        profile_alias="max-c",
        session_id=session_id,
        created_at=at(-50),
        updated_at=at(-50),
    )
    insert(
        db,
        "worker_bindings",
        binding_id=f"bind-{cell_id}",
        cell_id=cell_id,
        generation=generation,
        session_id=session_id,
        profile_alias="max-c",
        state="active",
        bound_at=at(-49),
    )


def admit(db: Database, issue_id: str, *, state: str = "in_development") -> None:
    insert(
        db,
        "admitted_issues",
        issue_id=issue_id,
        project_key=PROJECT,
        priority=1,
        state=state,
        instruction_id=f"instr-{issue_id}",
        admitted_at=at(0),
        updated_at=at(1),
    )
    insert(
        db,
        "work_nodes",
        node_id=f"roadmap:{issue_id.lower()}",
        schema_version=1,
        project_key=PROJECT,
        kind="roadmap",
        issue_id=issue_id,
        title=f"Deliver {issue_id}",
        deliverable=f"See https://linear.app/jo-demo/issue/{issue_id}/x",
        state="running",
        created_at=at(0),
        updated_at=at(0),
    )
    event(db, "issue.admitted", "issue", issue_id, actor="operator")


def attempt(
    db: Database,
    issue_id: str,
    *,
    assignment_id: str,
    claim_id: str,
    lease_id: str,
    state: str = "acknowledged",
    claim_state: str = "active",
    cell_id: str = CELL,
    session_id: str = SESSION,
    package_hash: str | None = PACKAGE_HASH,
    minute: float = 5,
) -> None:
    insert(
        db,
        "work_claims",
        claim_id=claim_id,
        project_key=PROJECT,
        issue_id=issue_id,
        cell_id=cell_id,
        role="development",
        state=claim_state,
        opened_at=at(minute),
        closed_at=None if claim_state == "active" else at(minute + 300),
        closed_reason=None if claim_state == "active" else "terminal:merged",
        updated_at=at(minute),
    )
    insert(
        db,
        "worktree_leases",
        lease_id=lease_id,
        project_key=PROJECT,
        issue_id=issue_id,
        repo_path="/repo",
        path=f"/worktrees/{issue_id}/{lease_id}",
        branch=f"feature/{issue_id.lower()}",
        remote="origin",
        state="active",
        acquired_at=at(minute),
        updated_at=at(minute),
    )
    insert(
        db,
        "lead_assignments",
        assignment_id=assignment_id,
        schema_version=1,
        project_key=PROJECT,
        issue_id=issue_id,
        cell_id=cell_id,
        session_id=session_id,
        profile_alias="max-c",
        instruction_id=f"instr-{assignment_id}",
        queue_transition="in_development",
        state=state,
        created_at=at(minute),
        updated_at=at(minute + 1),
        acknowledged_at=at(minute + 1) if state != "published" else None,
        package_hash=package_hash,
        worktree_lease_id=lease_id,
        work_claim_id=claim_id,
    )
    event(db, "work_claim.opened", "work_claim", claim_id)
    event(db, "assignment.published", "lead_assignment", assignment_id)


def candidate(
    db: Database, issue_id: str, sha: str, event_id: str, *, minute: float
) -> None:
    insert(
        db,
        "candidate_provenance",
        project_key=PROJECT,
        issue_id=issue_id,
        candidate_sha=sha,
        event_id=event_id,
        capture_state="captured",
        captured_at=at(minute),
    )


def publication(
    db: Database, sha: str, publication_id: str, number: int, *, minute: float
) -> None:
    insert(
        db,
        "candidate_pull_requests",
        publication_id=publication_id,
        project_key=PROJECT,
        repository=REPO,
        head_ref="feature/x",
        head_sha=sha,
        base_ref="main",
        first_event_id=f"first-{publication_id}",
        state="published",
        pr_number=number,
        request_json="{}",
        created_at=at(minute),
        updated_at=at(minute + 0.5),
    )


def wake(
    db: Database,
    issue_id: str,
    sha: str,
    event_id: str,
    *,
    state: str,
    minute: float,
    admitted: bool = True,
    attempts: int = 2,
    claim_expires_at: str | None = None,
) -> None:
    insert(
        db,
        "wake_deliveries",
        project_key=PROJECT,
        event_id=event_id,
        status="FABLE_READY",
        issue_id=issue_id,
        candidate_sha=sha,
        base_sha="b" * 40,
        branch="feature/x",
        manifest_path="/m.json",
        manifest_digest="d" * 64,
        manifest_device=1,
        manifest_inode=2,
        manifest_size=3,
        manifest_mtime_ns=4,
        manifest_mode=420,
        state=state,
        thread_id="reviewer-seat:ao-demo",
        attempts=attempts,
        created_at=at(minute),
        updated_at=at(minute + 1),
        dispatched_at=at(minute + 0.5) if admitted else None,
        admission_kind="channel_receipt" if admitted else None,
        admitted_at=at(minute + 0.8) if admitted else None,
        claim_expires_at=claim_expires_at,
    )
    event(
        db,
        "wake_admission.retry_pending",
        "wake_delivery",
        f"wake:{PROJECT}:{event_id}",
        actor="codex_queue",
    )


def review(
    db: Database,
    issue_id: str,
    sha: str,
    event_id: str,
    *,
    state: str,
    number: int,
    merge_sha: str | None = None,
    reason: str | None = None,
    minute: float,
) -> str:
    review_id = f"review:{PROJECT}:{event_id}"
    insert(
        db,
        "reviews",
        review_id=review_id,
        project_key=PROJECT,
        issue_id=issue_id,
        event_id=event_id,
        repository=REPO,
        branch="feature/x",
        pr_number=number,
        reviewed_sha=sha,
        state=state,
        merge_sha=merge_sha,
        reason=reason,
        created_at=at(minute),
        updated_at=at(minute + 0.2),
    )
    event(db, "review.recorded", "review", review_id)
    return review_id


def settlement(
    db: Database,
    issue_id: str,
    sha: str,
    review_id: str,
    event_id: str,
    *,
    state: str,
    merge_sha: str | None,
    number: int,
    minute: float,
    lease_expires_at: str | None = None,
) -> None:
    insert(
        db,
        "merge_settlements",
        settlement_id=review_id,
        project_key=PROJECT,
        issue_id=issue_id,
        event_id=event_id,
        repository=REPO,
        branch="feature/x",
        pr_number=number,
        base_sha="b" * 40,
        candidate_sha=sha,
        thread_id="reviewer-seat:ao-demo",
        thread_generation=1,
        manifest_version=1,
        path="guarded",
        state=state,
        merge_sha=merge_sha,
        lease_expires_at=lease_expires_at,
        created_at=at(minute),
        updated_at=at(minute + 0.1),
    )
    event(db, f"settlement.{state}", "merge_settlement", review_id)


def ci(db: Database, sha: str, merge_sha: str, *, state: str, minute: float) -> None:
    insert(
        db,
        "ci_merge_ledger",
        project_key=PROJECT,
        merge_sha=merge_sha,
        repository=REPO,
        pr_number=455,
        integration_branch="main",
        candidate_sha=sha,
        candidate_branch="feature/x",
        state=state,
        reason="ci_not_configured",
        recorded_at=at(minute),
        updated_at=at(minute + 0.1),
    )


def activation_intent(
    db: Database, merge_sha: str, *, state: str, minute: float
) -> None:
    insert(
        db,
        "activation_applies",
        apply_id=f"activate:{merge_sha}",
        target_checkout=f"/checkouts/{merge_sha}",
        prior_generation=218,
        state=state,
        reason="active generation matches" if state == "verified" else None,
        created_at=at(minute),
        updated_at=at(minute + 1),
    )
    event(db, f"activation.{state}", "activation_apply", f"activate:{merge_sha}")


def activation_receipt(
    db: Database, issue_id: str, merge_sha: str, *, generation: int, minute: float
) -> None:
    insert(
        db,
        "control_operations",
        operation_id=f"op-{merge_sha[:8]}",
        schema_version=1,
        kind="merge.activated",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        dedup_key=f"merge.activated:{merge_sha}",
        result_json=json.dumps(
            {
                "activated_at": at(minute),
                "activated_generation": generation,
                "issue_id": issue_id,
                "merge_sha": merge_sha,
            }
        ),
        state="acknowledged",
        created_at=at(minute),
        updated_at=at(minute),
    )


def correction(
    db: Database,
    issue_id: str,
    sha: str,
    correction_id: str,
    *,
    state: str,
    minute: float,
) -> None:
    insert(
        db,
        "lead_corrections",
        correction_id=correction_id,
        project_key=PROJECT,
        issue_id=issue_id,
        source="codex_review",
        repository=REPO,
        branch="feature/x",
        pr_number=0,
        reviewed_sha=sha,
        packets_json="[]",
        state=state,
        created_at=at(minute),
        acknowledged_at=at(minute + 0.5),
    )
    event(db, f"lead_correction.{state}", "lead_correction", correction_id)


def full_trace(
    db: Database,
    issue_id: str = "INFRA-7001",
    *,
    activation: str | None = "verified",
    receipt: bool = True,
) -> Trace:
    """work -> correction -> review -> integration -> merge -> activation,
    shaped like the live INFRA-510 trace. ``activation`` is the
    ``activate:<merge_sha>`` intent's state (``None`` = no intent row
    yet); ``receipt`` controls the ``merge.activated`` receipt."""

    suffix = issue_id.lower().replace("-", "")
    trace = Trace(
        issue_id=issue_id,
        assignment_id=f"asg-{suffix}",
        claim_id=f"clm-{suffix}",
        lease_id=f"lse-{suffix}",
        first_sha=("1" + suffix).ljust(40, "a")[:40],
        second_sha=("2" + suffix).ljust(40, "b")[:40],
        first_event=f"candidate_ready-{suffix}-first",
        second_event=f"candidate_ready-{suffix}-second",
        first_review="",
        second_review="",
        correction_id=f"cor-{suffix}",
        merge_sha=("9" + suffix).ljust(40, "c")[:40],
    )
    admit(db, issue_id, state="done")
    attempt(
        db,
        issue_id,
        assignment_id=trace.assignment_id,
        claim_id=trace.claim_id,
        lease_id=trace.lease_id,
        state="superseded",
        claim_state="closed",
    )
    candidate(db, issue_id, trace.first_sha, trace.first_event, minute=30)
    publication(db, trace.first_sha, f"pub1-{suffix}", 454, minute=30.5)
    wake(db, issue_id, trace.first_sha, trace.first_event, state="completed", minute=31)
    trace.first_review = review(
        db,
        issue_id,
        trace.first_sha,
        trace.first_event,
        state="superseded",
        number=0,
        minute=38,
    )
    correction(
        db,
        issue_id,
        trace.first_sha,
        trace.correction_id,
        state="resolved",
        minute=38.1,
    )
    candidate(db, issue_id, trace.second_sha, trace.second_event, minute=47)
    publication(db, trace.second_sha, f"pub2-{suffix}", 455, minute=47.5)
    wake(
        db,
        issue_id,
        trace.second_sha,
        trace.second_event,
        state="completed",
        minute=48,
    )
    trace.second_review = review(
        db,
        issue_id,
        trace.second_sha,
        trace.second_event,
        state="merged",
        number=455,
        merge_sha=trace.merge_sha,
        reason="proven reviewed_tree_equivalent",
        minute=55,
    )
    insert(
        db,
        "aggregate_stack_members",
        project_key=PROJECT,
        pr_number=460,
        candidate_sha=trace.second_sha,
        issue_id=issue_id,
        review_id=trace.second_review,
        stacked_head_sha="e" * 40,
        position=1,
        incorporation_kind="ancestor",
        state="integrated",
        stacked_at=at(54),
        updated_at=at(55),
    )
    settlement(
        db,
        issue_id,
        trace.second_sha,
        trace.second_review,
        trace.second_event,
        state="settled",
        merge_sha=trace.merge_sha,
        number=455,
        minute=55.1,
    )
    ci(db, trace.second_sha, trace.merge_sha, state="resolved", minute=55.2)
    if activation is not None:
        activation_intent(db, trace.merge_sha, state=activation, minute=55.5)
    if receipt:
        activation_receipt(db, issue_id, trace.merge_sha, generation=219, minute=56.5)
    return trace
