"""Reconcile stale local queue projections from live Linear reads (INFRA-230)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.linear import (
    ExternalEffectStore,
    LinearClient,
    LinearIssue,
    LinearProjection,
)
from hermes_orchestrator.linear_reconcile import (
    LinearQueueReconciler,
    build_linear_queue_reconciler,
)
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.work_claims import WorkClaims

NOW = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)
NOW_ISO = NOW.isoformat()


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def seed_issue(
    database: Database,
    issue_id: str,
    *,
    project_key: str = "demo",
    state: str = "review",
    admitted_at: str = NOW_ISO,
    updated_at: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES (?, ?, 1, ?, ?, 1, 0, ?, ?)",
            (
                issue_id,
                project_key,
                state,
                f"chat-{issue_id}",
                admitted_at,
                updated_at or admitted_at,
            ),
        )


def seed_lease(
    database: Database,
    *,
    issue_id: str,
    project_key: str = "demo",
    lease_id: str | None = None,
    state: str = "active",
) -> str:
    lid = lease_id or f"lease-{issue_id}"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, "
            "updated_at) VALUES (?, ?, ?, '/repo', '/repo/wt', 'feature/x', "
            "'origin', ?, ?, ?)",
            (lid, project_key, issue_id, state, NOW_ISO, NOW_ISO),
        )
    return lid


INFRA_210_MERGE_SHA = "f5dee512039d197d1c8f5061a52a75f454b3decc"


def seed_review(
    database: Database,
    *,
    review_id: str,
    issue_id: str,
    project_key: str = "demo",
    state: str = "merged",
    merge_sha: str | None = INFRA_210_MERGE_SHA,
    pr_number: int = 40,
    repository: str = "j-paterson/demo",
    branch: str = "feature/x",
    event_id: str | None = None,
    reviewed_sha: str = "a" * 40,
    created_at: str = NOW_ISO,
    updated_at: str = NOW_ISO,
) -> None:
    """One raw ``reviews`` row -- exact column list from migration 0008."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews("
            "review_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, reviewed_sha, state, merge_sha, reason, "
            "projection_json, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)",
            (
                review_id,
                project_key,
                issue_id,
                event_id or f"event-{review_id}",
                repository,
                branch,
                pr_number,
                reviewed_sha,
                state,
                merge_sha,
                created_at,
                updated_at,
            ),
        )


def seed_settlement(
    database: Database,
    *,
    settlement_id: str,
    issue_id: str,
    project_key: str = "demo",
    state: str = "settled",
    event_id: str | None = None,
    repository: str = "j-paterson/demo",
    branch: str = "feature/x",
    pr_number: int = 40,
    base_sha: str = "b" * 40,
    candidate_sha: str = "c" * 40,
    thread_id: str = "thread-1",
    thread_generation: int = 1,
    manifest_version: int = 1,
    path: str = "guarded",
    created_at: str = NOW_ISO,
    updated_at: str = NOW_ISO,
) -> None:
    """One raw ``merge_settlements`` row -- exact column list from
    migration 0034. ``settlement_id`` must equal the paired review's
    ``review_id`` for ``_completion_proof``'s join to find it."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO merge_settlements("
            "settlement_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, base_sha, candidate_sha, thread_id, "
            "thread_generation, manifest_version, path, state, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                settlement_id,
                project_key,
                issue_id,
                event_id or f"event-{settlement_id}",
                repository,
                branch,
                pr_number,
                base_sha,
                candidate_sha,
                thread_id,
                thread_generation,
                manifest_version,
                path,
                state,
                created_at,
                updated_at,
            ),
        )


def read_row(database: Database, issue_id: str) -> Any:
    return database.execute(
        "SELECT * FROM admitted_issues WHERE issue_id = ?", (issue_id,)
    ).fetchone()


def event_count(database: Database, event_type: str, aggregate_id: str) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ? AND aggregate_id = ?",
            (event_type, aggregate_id),
        )
    )


def linear_issue(**overrides: Any) -> LinearIssue:
    values: dict[str, Any] = {
        "issue_id": "ENG-431",
        "linear_id": "lin-1",
        "status": "Done",
        "state_id": "state-done",
        "assignee_id": "user-ryan",
        "team_id": "team-eng",
        "revision": "rev-1",
    }
    values.update(overrides)
    return LinearIssue(**values)


@dataclass
class ScriptedLinearReads:
    """Read-only Linear port scripted per issue id."""

    issues: dict[str, LinearIssue] = field(default_factory=dict)
    errors: dict[str, Exception] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def get_issue(self, issue_id: str) -> LinearIssue:
        self.calls.append(issue_id)
        if issue_id in self.errors:
            raise self.errors[issue_id]
        return self.issues[issue_id]


@dataclass
class FakeCustodian:
    """Records ``reclaim_requested`` calls (INFRA-386); database-backed.

    Simulates a successful bounded drain -- every requested lease of
    ``project_key`` (up to ``limit``) flips straight to ``reclaimed`` --
    unless ``project_key`` is in ``fail_project_keys``, in which case the
    call raises instead, leaving every row exactly as found.
    """

    database: Database
    fail_project_keys: frozenset[str] = field(default_factory=frozenset)
    reclaim_requested_calls: list[tuple[str, int, str]] = field(default_factory=list)
    reclaimed_lease_ids: list[str] = field(default_factory=list)

    def reclaim_requested(
        self,
        project_key: str,
        *,
        limit: int = 8,
        now: datetime | None = None,
        integration_branch: str,
    ) -> dict[str, list[dict[str, Any]]]:
        self.reclaim_requested_calls.append((project_key, limit, integration_branch))
        if project_key in self.fail_project_keys:
            raise RuntimeError(f"reclaim blocked for {project_key}")
        rows = self.database.execute(
            "SELECT lease_id FROM worktree_leases WHERE project_key = ? "
            "AND cleanup_requested_at IS NOT NULL "
            "AND state IN ('active', 'checkpointed') "
            "ORDER BY cleanup_requested_at ASC, rowid ASC LIMIT ?",
            (project_key, limit),
        ).fetchall()
        reclaimed: list[dict[str, Any]] = []
        with self.database.transaction() as connection:
            for row in rows:
                lease_id = str(row["lease_id"])
                connection.execute(
                    "UPDATE worktree_leases SET state = 'reclaimed' "
                    "WHERE lease_id = ?",
                    (lease_id,),
                )
                self.reclaimed_lease_ids.append(lease_id)
                reclaimed.append({"lease_id": lease_id})
        return {"reclaimed": reclaimed, "deferred": [], "archived": []}


@dataclass
class RecordingLinearWriter:
    """Idempotent fake ``LinearProjector`` mirroring ``RecordingLinear``
    in ``tests/integration/test_codex_merge_acceptance.py``: replays a
    previously seen effect id as a no-op, and can be told to raise for
    one issue id so a failure can be proven isolated."""

    fail_issue_ids: frozenset[str] = field(default_factory=frozenset)
    calls: list[tuple[str, str | None, str, str]] = field(default_factory=list)
    effect_ids: list[str] = field(default_factory=list)

    async def project(
        self, issue_id: str, target: LinearProjection, effect_id: str
    ) -> object:
        if issue_id in self.fail_issue_ids:
            raise RuntimeError(f"linear write failed for {issue_id}")
        if effect_id in self.effect_ids:
            return object()
        self.effect_ids.append(effect_id)
        self.calls.append((issue_id, target.status, target.assignee_alias, effect_id))
        return object()


def make_reconciler(
    database: Database,
    *,
    linear_reads: ScriptedLinearReads,
    custodian: FakeCustodian | None = None,
    max_reads: int | None = None,
    linear_writer: RecordingLinearWriter | None = None,
) -> LinearQueueReconciler:
    events = EventStore(database)
    claims = WorkClaims(database, events=events)
    queue = QueueService(database, events, registered_projects=(), claims=claims)
    from hermes_orchestrator.worktrees import WorktreeLeases

    leases = WorktreeLeases(database, events)
    return LinearQueueReconciler(
        database,
        queue=queue,
        linear_reads=linear_reads,
        events=events,
        custodian=custodian,
        leases=leases,
        max_reads=max_reads,
        linear_writer=linear_writer,
    )


def test_review_row_done_in_linear_completes_and_closes_claims(
    database: Database,
) -> None:
    seed_issue(database, "ENG-431", state="review")
    events = EventStore(database)
    claims = WorkClaims(database, events=events)
    claims.open(
        project_key="demo",
        issue_id="ENG-431",
        cell_id="cell-1",
        role="review",
    )
    linear_reads = ScriptedLinearReads(issues={"ENG-431": linear_issue(status="Done")})
    reconciler = make_reconciler(database, linear_reads=linear_reads)

    report = reconciler.run()

    row = read_row(database, "ENG-431")
    assert row["state"] == "done"
    assert claims.active_for_issue("ENG-431") == []
    assert event_count(database, "issue.reconciled_from_linear", "ENG-431") == 1
    assert report.completed == 1
    assert report.unchanged == 0
    assert report.unavailable == 0
    outcome = report.outcomes[0]
    assert outcome.action == "completed"
    assert outcome.linear_status == "Done"


def test_lease_cleanup_is_requested_and_reclaimed(database: Database) -> None:
    """INFRA-386: Linear-driven completion enqueues a durable cleanup
    request for the issue's live lease, then makes one best-effort
    bounded ``reclaim_requested`` attempt -- never the old checkpoint/
    push chain."""

    seed_issue(database, "ENG-431", state="review")
    lease_id = seed_lease(database, issue_id="ENG-431")
    linear_reads = ScriptedLinearReads(issues={"ENG-431": linear_issue(status="Done")})
    custodian = FakeCustodian(database=database)
    reconciler = make_reconciler(
        database, linear_reads=linear_reads, custodian=custodian
    )

    report = reconciler.run()

    assert custodian.reclaim_requested_calls == [("demo", 1, "main")]
    assert custodian.reclaimed_lease_ids == [lease_id]
    lease_row = database.execute(
        "SELECT state, cleanup_requested_at, cleanup_reason "
        "FROM worktree_leases WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    assert lease_row["state"] == "reclaimed"
    assert lease_row["cleanup_requested_at"] is not None
    assert lease_row["cleanup_reason"] == "linear reconcile ENG-431"
    assert report.completed == 1


def test_custodian_exception_leaves_lease_queued_and_still_completes(
    database: Database,
) -> None:
    """A ``reclaim_requested`` failure is fail-soft: the durable request
    stays queued (for the next automatic attempt) and the lease is
    never force-released; the Linear-driven completion is unaffected."""

    seed_issue(database, "ENG-431", state="review")
    lease_id = seed_lease(database, issue_id="ENG-431")
    linear_reads = ScriptedLinearReads(issues={"ENG-431": linear_issue(status="Done")})
    custodian = FakeCustodian(database=database, fail_project_keys=frozenset({"demo"}))
    reconciler = make_reconciler(
        database, linear_reads=linear_reads, custodian=custodian
    )

    report = reconciler.run()

    assert custodian.reclaim_requested_calls == [("demo", 1, "main")]
    assert custodian.reclaimed_lease_ids == []
    lease_row = database.execute(
        "SELECT state, cleanup_requested_at FROM worktree_leases WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    assert lease_row["state"] == "active"
    assert lease_row["cleanup_requested_at"] is not None
    row = read_row(database, "ENG-431")
    assert row["state"] == "done"
    assert report.completed == 1


def test_release_leases_request_only_without_custodian(database: Database) -> None:
    """No custodian wired -> the durable request is still enqueued, but
    no reclaim attempt is made (request-only fallback)."""

    seed_issue(database, "ENG-431", state="review")
    lease_id = seed_lease(database, issue_id="ENG-431")
    linear_reads = ScriptedLinearReads(issues={"ENG-431": linear_issue(status="Done")})
    reconciler = make_reconciler(database, linear_reads=linear_reads)

    report = reconciler.run()

    lease_row = database.execute(
        "SELECT state, cleanup_requested_at FROM worktree_leases WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    assert lease_row["state"] == "active"
    assert lease_row["cleanup_requested_at"] is not None
    assert report.completed == 1


def test_release_leases_reports_and_skips_without_leases_store(
    database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    """No ``WorktreeLeases`` store wired at all -> reported, never
    raised; completion still proceeds."""

    seed_issue(database, "ENG-431", state="review")
    linear_reads = ScriptedLinearReads(issues={"ENG-431": linear_issue(status="Done")})
    events = EventStore(database)
    claims = WorkClaims(database, events=events)
    queue = QueueService(database, events, registered_projects=(), claims=claims)
    reconciler = LinearQueueReconciler(
        database,
        queue=queue,
        linear_reads=linear_reads,
        events=events,
        custodian=None,
        leases=None,
    )

    report = reconciler.run()

    assert report.completed == 1
    row = read_row(database, "ENG-431")
    assert row["state"] == "done"
    assert "no WorktreeLeases store is wired" in capsys.readouterr().err
    assert report.completed == 1
    assert report.unavailable == 0


def test_queued_row_done_in_linear_completes(database: Database) -> None:
    seed_issue(database, "ENG-500", state="queued")
    linear_reads = ScriptedLinearReads(issues={"ENG-500": linear_issue(status="Done")})
    reconciler = make_reconciler(database, linear_reads=linear_reads)

    report = reconciler.run()

    row = read_row(database, "ENG-500")
    assert row["state"] == "done"
    assert report.completed == 1


def test_non_terminal_status_leaves_row_untouched(database: Database) -> None:
    seed_issue(database, "ENG-600", state="review", updated_at=NOW_ISO)
    linear_reads = ScriptedLinearReads(
        issues={"ENG-600": linear_issue(status="In Development")}
    )
    reconciler = make_reconciler(database, linear_reads=linear_reads)

    before = read_row(database, "ENG-600")
    report = reconciler.run()
    after = read_row(database, "ENG-600")

    assert after["state"] == before["state"] == "review"
    assert after["updated_at"] == before["updated_at"] == NOW_ISO
    assert report.completed == 0
    assert report.unchanged == 1
    assert report.outcomes[0].action == "unchanged"
    assert report.outcomes[0].linear_status == "In Development"


def test_one_issue_read_failure_isolates_and_other_project_still_completes(
    database: Database,
) -> None:
    seed_issue(database, "ENG-1", project_key="alpha", state="review")
    seed_issue(database, "ENG-2", project_key="beta", state="review")
    linear_reads = ScriptedLinearReads(
        issues={"ENG-2": linear_issue(status="Done")},
        errors={"ENG-1": RuntimeError("linear timed out")},
    )
    reconciler = make_reconciler(database, linear_reads=linear_reads)

    report = reconciler.run()

    row_1 = read_row(database, "ENG-1")
    row_2 = read_row(database, "ENG-2")
    assert row_1["state"] == "review"
    assert row_2["state"] == "done"
    assert report.completed == 1
    assert report.unavailable == 1
    assert event_count(database, "issue.linear_unavailable", "ENG-1") == 1

    outcomes_by_id = {outcome.issue_id: outcome for outcome in report.outcomes}
    assert outcomes_by_id["ENG-1"].action == "unavailable"
    assert outcomes_by_id["ENG-2"].action == "completed"


def test_done_row_is_never_read_or_moved(database: Database) -> None:
    seed_issue(database, "ENG-9", state="done", updated_at=NOW_ISO)
    linear_reads = ScriptedLinearReads()
    reconciler = make_reconciler(database, linear_reads=linear_reads)

    report = reconciler.run()

    assert linear_reads.calls == []
    row = read_row(database, "ENG-9")
    assert row["state"] == "done"
    assert row["updated_at"] == NOW_ISO
    assert report.outcomes == ()


def test_max_reads_bounds_the_pass(database: Database) -> None:
    seed_issue(database, "ENG-1", project_key="alpha", state="review")
    seed_issue(database, "ENG-2", project_key="beta", state="review")
    linear_reads = ScriptedLinearReads(
        issues={
            "ENG-1": linear_issue(status="Done"),
            "ENG-2": linear_issue(status="Done"),
        }
    )
    reconciler = make_reconciler(database, linear_reads=linear_reads, max_reads=1)

    report = reconciler.run()

    assert len(linear_reads.calls) == 1
    assert report.completed == 1
    assert report.unchanged == 1
    budget_exhausted = [
        outcome
        for outcome in report.outcomes
        if outcome.detail == "read budget exhausted"
    ]
    assert len(budget_exhausted) == 1


def test_report_counts_add_up(database: Database) -> None:
    seed_issue(database, "ENG-1", project_key="alpha", state="review")
    seed_issue(database, "ENG-2", project_key="beta", state="queued")
    seed_issue(database, "ENG-3", project_key="gamma", state="in_development")
    linear_reads = ScriptedLinearReads(
        issues={
            "ENG-1": linear_issue(status="Done"),
            "ENG-2": linear_issue(status="In Development"),
        },
        errors={"ENG-3": RuntimeError("boom")},
    )
    reconciler = make_reconciler(database, linear_reads=linear_reads)

    report = reconciler.run()

    assert len(report.outcomes) == 3
    assert report.completed + report.unchanged + report.unavailable == 3
    assert report.completed == 1
    assert report.unchanged == 1
    assert report.unavailable == 1
    payload = report.as_dict()
    assert payload["completed"] == 1
    assert len(payload["outcomes"]) == 3


def test_build_linear_queue_reconciler_constructs_working_instance(
    database: Database,
) -> None:
    seed_issue(database, "ENG-1", state="review")
    linear_reads = ScriptedLinearReads(issues={"ENG-1": linear_issue(status="Done")})
    reconciler = build_linear_queue_reconciler(database, linear_reads=linear_reads)

    report = reconciler.run()

    row = read_row(database, "ENG-1")
    assert row["state"] == "done"
    assert report.completed == 1


# --- INFRA-230 (Sol d3b5c972): project_completed, the reverse direction ----


def test_local_done_with_settled_merge_restores_linear_to_done(
    database: Database,
) -> None:
    """The live INFRA-210 case: local ``admitted_issues`` row already
    ``done``, Linear still reporting a non-terminal status, and an
    exact settled-merge proof (review merged with a merge sha, joined
    settlement settled) -- restores Linear to Done exactly once without
    touching the local row or reopening implementation. A second pass
    once Linear itself reports Done is unchanged with no second write.
    """

    seed_issue(database, "ENG-210", state="done", updated_at=NOW_ISO)
    seed_review(database, review_id="rev-210", issue_id="ENG-210")
    seed_settlement(database, settlement_id="rev-210", issue_id="ENG-210")
    linear_reads = ScriptedLinearReads(
        issues={"ENG-210": linear_issue(status="In Progress")}
    )
    writer = RecordingLinearWriter()
    reconciler = make_reconciler(
        database, linear_reads=linear_reads, linear_writer=writer
    )

    before = read_row(database, "ENG-210")
    report = asyncio.run(reconciler.project_completed())
    after = read_row(database, "ENG-210")

    assert after["state"] == before["state"] == "done"
    assert after["updated_at"] == before["updated_at"] == NOW_ISO
    assert report.completed == 1
    assert report.unchanged == 0
    assert report.unavailable == 0
    assert report.refused == 0
    assert writer.calls == [
        ("ENG-210", "Done", "operator", "linear:ENG-210:merge-settled-done:rev-210")
    ]
    assert event_count(database, "issue.linear_restored_done", "ENG-210") == 1
    outcome = report.outcomes[0]
    assert outcome.action == "completed"
    assert outcome.linear_status == "In Progress"

    # A second pass, with Linear now genuinely Done, is a no-op: no
    # second write and no second journal entry.
    linear_reads.issues["ENG-210"] = linear_issue(status="Done")
    second_report = asyncio.run(reconciler.project_completed())

    assert second_report.completed == 0
    assert second_report.unchanged == 1
    assert len(writer.calls) == 1
    assert event_count(database, "issue.linear_restored_done", "ENG-210") == 1


def test_local_done_without_authoritative_proof_never_touches_linear(
    database: Database,
) -> None:
    """A ``done`` issue is only a candidate with an exact settled-merge
    proof: no reviews row at all, a review that never merged, and a
    settlement that never settled are all excluded before any Linear
    read or write is attempted."""

    seed_issue(database, "ENG-1", state="done")  # no reviews row at all

    seed_issue(database, "ENG-2", state="done")
    seed_review(
        database,
        review_id="rev-2",
        issue_id="ENG-2",
        state="approved",
        merge_sha=None,
    )
    seed_settlement(database, settlement_id="rev-2", issue_id="ENG-2")

    seed_issue(database, "ENG-3", state="done")
    seed_review(database, review_id="rev-3", issue_id="ENG-3")
    seed_settlement(
        database, settlement_id="rev-3", issue_id="ENG-3", state="recorded"
    )

    linear_reads = ScriptedLinearReads()
    writer = RecordingLinearWriter()
    reconciler = make_reconciler(
        database, linear_reads=linear_reads, linear_writer=writer
    )

    report = asyncio.run(reconciler.project_completed())

    assert linear_reads.calls == []
    assert writer.calls == []
    assert report.outcomes == ()
    assert report.completed == 0


def test_writer_failure_isolates_one_issue_and_other_project_still_completes(
    database: Database,
) -> None:
    seed_issue(database, "ENG-1", project_key="alpha", state="done")
    seed_review(database, review_id="rev-1", issue_id="ENG-1")
    seed_settlement(database, settlement_id="rev-1", issue_id="ENG-1")

    seed_issue(database, "ENG-2", project_key="beta", state="done")
    seed_review(database, review_id="rev-2", issue_id="ENG-2")
    seed_settlement(database, settlement_id="rev-2", issue_id="ENG-2")

    linear_reads = ScriptedLinearReads(
        issues={
            "ENG-1": linear_issue(status="In Development"),
            "ENG-2": linear_issue(status="In Development"),
        }
    )
    writer = RecordingLinearWriter(fail_issue_ids=frozenset({"ENG-1"}))
    reconciler = make_reconciler(
        database, linear_reads=linear_reads, linear_writer=writer
    )

    report = asyncio.run(reconciler.project_completed())

    outcomes_by_id = {outcome.issue_id: outcome for outcome in report.outcomes}
    assert outcomes_by_id["ENG-1"].action == "unavailable"
    assert outcomes_by_id["ENG-2"].action == "completed"
    assert report.completed == 1
    assert report.unavailable == 1
    assert event_count(database, "issue.linear_unavailable", "ENG-1") == 1
    assert writer.calls == [
        ("ENG-2", "Done", "operator", "linear:ENG-2:merge-settled-done:rev-2")
    ]
    row_1 = read_row(database, "ENG-1")
    assert row_1["state"] == "done"


def test_no_linear_writer_configured_refuses_without_crashing(
    database: Database,
) -> None:
    seed_issue(database, "ENG-1", state="done")
    seed_review(database, review_id="rev-1", issue_id="ENG-1")
    seed_settlement(database, settlement_id="rev-1", issue_id="ENG-1")

    linear_reads = ScriptedLinearReads(
        issues={"ENG-1": linear_issue(status="In Development")}
    )
    reconciler = make_reconciler(
        database, linear_reads=linear_reads, linear_writer=None
    )

    report = asyncio.run(reconciler.project_completed())

    assert report.refused == 1
    assert report.completed == 0
    assert report.outcomes[0].action == "refused"
    assert report.outcomes[0].detail == "no linear writer"


def test_projection_not_applied_retires_once_and_never_repeats(
    database: Database,
) -> None:
    """INFRA-487 finding 5(d): Linear accepts the ``merge-settled-done``
    write and does not apply it -- a real, permanent mismatch, not the
    generic ``unavailable`` a transient read/write failure gets. The row
    retires with exactly one durable trace event, and a later pass --
    Linear still reporting the same non-terminal status, since it never
    actually applied the write -- never re-attempts the write and never
    re-journals ``issue.linear_unavailable``."""

    from tests.test_infra487_projection_verification import _LaggingLinear

    seed_issue(database, "ENG-487", state="done", updated_at=NOW_ISO)
    seed_review(database, review_id="rev-487", issue_id="ENG-487")
    seed_settlement(database, settlement_id="rev-487", issue_id="ENG-487")
    linear_reads = ScriptedLinearReads(
        issues={"ENG-487": linear_issue(status="In Development")}
    )
    linear = _LaggingLinear(stale_reads=0, applies_status=False)
    writer = LinearClient(
        transport=linear,
        effects=ExternalEffectStore(database),
        status_ids=_STATUS_IDS,
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        # ``_LaggingLinear`` (tests/test_infra487_projection_
        # verification.py) answers a fixed "team-engineering" -- unlike
        # this module's own ``real_linear_client``, which is composed
        # for ``backlog_transport``'s "team-eng".
        expected_team_id="team-engineering",
    )
    reconciler = make_reconciler(
        database, linear_reads=linear_reads, linear_writer=writer
    )

    report = asyncio.run(reconciler.project_completed())

    assert report.completed == 0
    assert report.unavailable == 0
    assert report.retired == 1
    outcome = report.outcomes[0]
    assert outcome.action == "retired"
    assert "status projection verification failed" in outcome.detail
    effect_id = "linear:ENG-487:merge-settled-done:rev-487"
    effect = ExternalEffectStore(database).get(effect_id)
    assert effect is not None
    assert effect.state == "completed"
    assert effect.response["retired"] is True
    assert (
        event_count(database, "issue.linear_projection_not_applied", "ENG-487") == 1
    )
    assert event_count(database, "issue.linear_unavailable", "ENG-487") == 0

    # A second pass retires again without a second write attempt or a
    # second event.
    second = asyncio.run(reconciler.project_completed())

    assert second.retired == 1
    assert second.outcomes[0].action == "retired"
    assert (
        event_count(database, "issue.linear_projection_not_applied", "ENG-487") == 1
    )
    assert len(linear.updates) == 1


# -- INFRA-349 (Sol correction a08be9ae, packet 4) ----------------------
#
# The composed path for the broadened Backlog -> Done carve-out. Every
# test below drives ``LinearQueueReconciler.project_completed`` -- the
# ONLY production owner that mints the ``merge-settled-done`` effect-id
# prefix -- with the REAL ``LinearClient`` behind a fake transport, so
# the gate that actually authorizes the terminal transition is exercised
# end to end rather than through a direct ``LinearClient.project`` call.

#: The One-All team's real Backlog workflow state id from the production
#: incident: an UNCONFIGURED state whose Linear ``type`` is ``backlog``.
BACKLOG_STATE_ID = "61378307-656e-47e9-922d-91224c3e8d84"

_STATUS_IDS = {
    "Todo": "state-todo",
    "In Development": "state-development",
    "Review": "state-review",
    "QA": "state-qa",
    "Done": "state-done",
}


def real_linear_client(database: Database, transport: Any) -> Any:
    """The production projection client, sharing the reconciler's own
    ``external_effects`` journal."""

    from hermes_orchestrator.linear import ExternalEffectStore, LinearClient

    return LinearClient(
        transport=transport,
        effects=ExternalEffectStore(database),
        status_ids=_STATUS_IDS,
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-eng",
    )


def backlog_transport(
    *, state_id: str = BACKLOG_STATE_ID, state_type: str | None = "backlog"
) -> Any:
    from tests.test_linear import RecordingLinearTransport

    transport = RecordingLinearTransport()
    transport.team_id = "team-eng"
    transport.issue(
        status="Backlog",
        state_id=state_id,
        assignee_id="user-operator",
        revision="backlog-r1",
        state_type=state_type,
    )
    return transport


def effect_rows(database: Database) -> list[tuple[str, str]]:
    return [
        (str(row["effect_id"]), str(row["state"]))
        for row in database.execute(
            "SELECT effect_id, state FROM external_effects ORDER BY effect_id"
        ).fetchall()
    ]


def issue_updates(transport: Any) -> list[dict[str, Any]]:
    return [
        variables
        for operation, variables in zip(
            transport.operations, transport.variables, strict=True
        )
        if operation == "IssueUpdate"
    ]


def composed_reconciler(
    database: Database, transport: Any, *, linear_status: str = "Backlog"
) -> LinearQueueReconciler:
    reads = ScriptedLinearReads(
        issues={
            "ENG-349": linear_issue(
                issue_id="ENG-349",
                status=linear_status,
                state_id=BACKLOG_STATE_ID,
                assignee_id="user-operator",
                team_id="team-eng",
            )
        }
    )
    return make_reconciler(
        database,
        linear_reads=reads,
        linear_writer=real_linear_client(database, transport),
    )


def seed_exact_proof(database: Database, *, issue_id: str = "ENG-349") -> None:
    seed_review(database, review_id="rev-349", issue_id=issue_id)
    seed_settlement(database, settlement_id="rev-349", issue_id=issue_id)


def test_backlog_source_reaches_done_only_through_the_composed_proof(
    database: Database,
) -> None:
    """Packet 4, required test 1. Linear sits in an UNCONFIGURED workflow
    state whose type is ``backlog``; the local row is exactly ``done``
    and carries the exact settled merged review/settlement identity.

    Through ``project_completed`` with the real client, that mints ONE
    ``merge-settled-done`` intent and ONE ``IssueUpdate`` to Done, and a
    replay is idempotent -- no second intent and no second mutation."""

    seed_issue(database, "ENG-349", state="done")
    seed_exact_proof(database)
    transport = backlog_transport()
    reconciler = composed_reconciler(database, transport)

    report = asyncio.run(reconciler.project_completed())

    assert report.completed == 1
    assert report.refused == 0 and report.unavailable == 0
    assert effect_rows(database) == [
        ("linear:ENG-349:merge-settled-done:rev-349", "completed")
    ]
    assert issue_updates(transport) == [
        {"id": "linear-eng-9", "input": {"stateId": "state-done"}}
    ]
    assert read_row(database, "ENG-349")["state"] == "done"
    assert event_count(database, "issue.linear_restored_done", "ENG-349") == 1

    # Idempotent replay: Linear now reports Done, so the pass is a stable
    # no-op -- one intent, one mutation, one journal entry.
    reconciler_again = composed_reconciler(database, transport, linear_status="Done")
    second = asyncio.run(reconciler_again.project_completed())

    assert second.completed == 0 and second.unchanged == 1
    assert effect_rows(database) == [
        ("linear:ENG-349:merge-settled-done:rev-349", "completed")
    ]
    assert len(issue_updates(transport)) == 1
    assert event_count(database, "issue.linear_restored_done", "ENG-349") == 1


def test_backlog_source_reaches_done_with_no_proof_left_behind_on_refusal(
    database: Database,
) -> None:
    """Packet 4, required test 2. Every missing, unsettled, cross-bound or
    locally-not-Done proof refuses through the SAME production entry
    point with ZERO external effects and ZERO Linear mutations -- the
    intent is journaled only after the proof is established, so a refused
    issue leaves nothing durable behind at all."""

    # 1. The settlement is missing entirely.
    seed_issue(database, "ENG-349", state="done")
    seed_review(database, review_id="rev-349", issue_id="ENG-349")
    transport = backlog_transport()
    report = asyncio.run(composed_reconciler(database, transport).project_completed())
    assert report.outcomes == ()
    assert effect_rows(database) == []
    assert transport.operations == []

    # 2. The settlement exists but never settled.
    seed_settlement(
        database, settlement_id="rev-349", issue_id="ENG-349", state="recorded"
    )
    report = asyncio.run(composed_reconciler(database, transport).project_completed())
    assert report.outcomes == ()
    assert effect_rows(database) == []
    assert transport.operations == []

    # 3. The settlement is settled but bound to ANOTHER issue: the join
    #    binds the review identity, and the issue identity is proven too.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE merge_settlements SET state = 'settled', issue_id = 'ENG-999' "
            "WHERE settlement_id = 'rev-349'"
        )
    report = asyncio.run(composed_reconciler(database, transport).project_completed())
    assert report.outcomes == ()
    assert effect_rows(database) == []
    assert transport.operations == []

    # 4. The settlement is settled but bound to ANOTHER review.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE merge_settlements SET issue_id = 'ENG-349', "
            "settlement_id = 'rev-other' WHERE settlement_id = 'rev-349'"
        )
    report = asyncio.run(composed_reconciler(database, transport).project_completed())
    assert report.outcomes == ()
    assert effect_rows(database) == []
    assert transport.operations == []

    # 5. The exact proof exists, but the LOCAL state is not Done.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE merge_settlements SET settlement_id = 'rev-349' "
            "WHERE settlement_id = 'rev-other'"
        )
        connection.execute(
            "UPDATE admitted_issues SET state = 'review' WHERE issue_id = 'ENG-349'"
        )
    report = asyncio.run(composed_reconciler(database, transport).project_completed())
    assert report.outcomes == ()
    assert effect_rows(database) == []
    assert transport.operations == []

    # ... and with the local row Done again, the same composed path DOES
    # reach Done: the refusals above were about the proof, not the source.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = 'ENG-349'"
        )
    report = asyncio.run(composed_reconciler(database, transport).project_completed())
    assert report.completed == 1
    assert effect_rows(database) == [
        ("linear:ENG-349:merge-settled-done:rev-349", "completed")
    ]
    assert len(issue_updates(transport)) == 1


def test_composed_backlog_done_keeps_the_ordinary_refusal_and_in_development(
    database: Database,
) -> None:
    """Packet 4, required test 3. The broadened carve-out grants no new
    authority: an ORDINARY effect id still refuses Backlog -> Done, and
    the pre-existing In Development recovery case still reaches Done
    through the same composed reconciler."""

    from hermes_orchestrator.linear import LinearProjection

    seed_issue(database, "ENG-349", state="done")
    seed_exact_proof(database)
    transport = backlog_transport()
    client = real_linear_client(database, transport)

    # The ordinary effect id is refused with the unchanged message, and
    # journals nothing.
    with pytest.raises(ValueError, match="Backlog -> Done is not allowed"):
        asyncio.run(
            client.project(
                "ENG-349",
                LinearProjection(status="Done", assignee_alias="operator"),
                "linear:ENG-349:after-merge:rev-349",
            )
        )
    assert effect_rows(database) == []
    assert issue_updates(transport) == []

    # The existing In Development source still recovers to Done through
    # the composed production path.
    in_development = backlog_transport(
        state_id="state-development", state_type="started"
    )
    reconciler = composed_reconciler(
        database, in_development, linear_status="In Development"
    )
    report = asyncio.run(reconciler.project_completed())

    assert report.completed == 1
    assert effect_rows(database) == [
        ("linear:ENG-349:merge-settled-done:rev-349", "completed")
    ]
    assert issue_updates(in_development) == [
        {"id": "linear-eng-9", "input": {"stateId": "state-done"}}
    ]


# -- INFRA-349, Sol correction 4f392a0c packet 3 ------------------------
#
# The deterministic merge-settled effect and its ``issue.linear_restored_
# done`` event are ONE exactly-once durable result. Before this, a replay
# whose live Linear read was still stale took the completed-effect branch
# (correctly performing no second mutation) and then appended a SECOND
# event with a fresh random id and reported ``completed`` again.


def restored_events(database: Database, issue_id: str = "ENG-349") -> list[str]:
    return [
        str(row["event_id"])
        for row in database.execute(
            "SELECT event_id FROM events WHERE event_type = "
            "'issue.linear_restored_done' AND aggregate_id = ? "
            "ORDER BY sequence",
            (issue_id,),
        ).fetchall()
    ]


def test_a_stale_backlog_replay_is_a_stable_no_op(database: Database) -> None:
    """Packet 3, required test 1. After one successful Backlog-to-Done
    run, replay ``project_completed`` with a STALL read -- Linear still
    reporting Backlog, the external observation the reconciler actually
    sees during an outage -- and prove one effect, one ``IssueUpdate``,
    one ``issue.linear_restored_done`` event, and NO second ``completed``
    outcome.

    The previous replay test avoided this by changing its read fixture to
    Done, so it never exercised the stale-observation/completed-journal
    branch at all."""

    seed_issue(database, "ENG-349", state="done")
    seed_exact_proof(database)
    transport = backlog_transport()
    report = asyncio.run(composed_reconciler(database, transport).project_completed())

    assert report.completed == 1
    assert len(restored_events(database)) == 1
    assert len(issue_updates(transport)) == 1

    # The live read is STILL Backlog (a stale external observation), and
    # the deterministic effect is already completed.
    stale = backlog_transport()
    stale.state_id = BACKLOG_STATE_ID
    replay = asyncio.run(composed_reconciler(database, stale).project_completed())

    assert replay.completed == 0
    assert replay.unchanged == 1
    assert [outcome.action for outcome in replay.outcomes] == ["unchanged"]
    assert "already recorded" in replay.outcomes[0].detail
    assert effect_rows(database) == [
        ("linear:ENG-349:merge-settled-done:rev-349", "completed")
    ]
    assert len(restored_events(database)) == 1
    assert issue_updates(stale) == []
    assert len(issue_updates(transport)) == 1


def test_a_crash_after_effect_completion_backfills_the_event_once(
    database: Database,
) -> None:
    """Packet 3, required test 2. A crash between completing the effect
    and appending its completion event leaves the projection applied with
    NO durable record of the completion. Recovery must backfill that event
    exactly once -- and every later replay must write nothing."""

    seed_issue(database, "ENG-349", state="done")
    seed_exact_proof(database)
    transport = backlog_transport()
    asyncio.run(composed_reconciler(database, transport).project_completed())
    assert len(restored_events(database)) == 1

    # The interruption: the effect is completed (the mutation landed) but
    # the completion event never made it.
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_type = 'issue.linear_restored_done'"
        )
    assert restored_events(database) == []

    stale = backlog_transport()
    recovered = asyncio.run(composed_reconciler(database, stale).project_completed())

    assert recovered.completed == 1
    assert len(restored_events(database)) == 1
    # No second mutation: the journal's completed response answered it.
    assert issue_updates(stale) == []

    # ... and every later replay writes nothing at all.
    again = backlog_transport()
    replay = asyncio.run(composed_reconciler(database, again).project_completed())
    assert replay.completed == 0 and replay.unchanged == 1
    assert len(restored_events(database)) == 1
    assert issue_updates(again) == []
    assert effect_rows(database) == [
        ("linear:ENG-349:merge-settled-done:rev-349", "completed")
    ]


def test_two_racing_reconcilers_produce_one_completion_event(
    tmp_path: Path,
) -> None:
    """Packet 3, required test 3. Two ``project_completed`` workers race
    around effect completion over their OWN connections. Exactly one
    durable completion event and exactly one ``completed`` outcome are
    produced; the loser reports a replay, never a second completion."""

    database = Database.open(tmp_path / "state.db")
    other = Database.open(tmp_path / "state.db")
    try:
        seed_issue(database, "ENG-349", state="done")
        seed_exact_proof(database)
        transport = backlog_transport()
        first = composed_reconciler(database, transport)
        second = composed_reconciler(other, transport)

        async def race() -> tuple[Any, Any]:
            winner = asyncio.Event()
            release = asyncio.Event()
            inner_execute = transport.execute

            async def execute(
                operation: str, query: str, variables: dict[str, Any]
            ) -> dict[str, Any]:
                result = await inner_execute(operation, query, variables)
                if operation == "IssueUpdate":
                    # Parked with the mutation applied and the effect about
                    # to complete: exactly the window a second worker's
                    # replay lands in.
                    winner.set()
                    await release.wait()
                return result

            transport.execute = execute  # type: ignore[assignment]

            async def loser() -> Any:
                await winner.wait()
                report = await second.project_completed()
                release.set()
                return report

            return await asyncio.gather(first.project_completed(), loser())

        won, lost = asyncio.run(race())

        # The loser was refused the live per-issue execution claim while
        # the winner held it, so it never touched Linear...
        assert won.completed == 1
        assert lost.completed == 0
        assert lost.unchanged == 1
        # ... and a further replay, now that the effect is completed, is
        # blocked by the deterministic event identity instead.
        replay = asyncio.run(second.project_completed())
        assert replay.completed == 0 and replay.unchanged == 1
        assert len(restored_events(database)) == 1
        assert len(issue_updates(transport)) == 1
        assert effect_rows(database) == [
            ("linear:ENG-349:merge-settled-done:rev-349", "completed")
        ]
    finally:
        other.close()
        database.close()
