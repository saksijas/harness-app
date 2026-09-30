"""Tests for the residual disposition writer (INFRA-274).

Every fixture seeds real durable rows through :meth:`Database.execute`
(mirroring ``tests/test_residual_completion.py``'s seeding style) and
drives :meth:`ResidualDispositionStore.apply_in` against real
collaborators (:class:`QueueService`, :class:`WorkGraphStore`,
:class:`LeadAssignments`, :class:`EventStore`) on a real
``Database.open`` connection, so the full write path is exercised
end-to-end rather than mocked.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest

from hermes_orchestrator.assignment_kinds import PRODUCT_IMPLEMENTATION
from hermes_orchestrator.cells import HARNESS_LANE
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import bind_node
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.project_work_graph import WorkGraphStore, issue_node_id
from hermes_orchestrator.queue import AdmissionDenied, QueueService
from hermes_orchestrator.residual_completion import ResidualDecision
from hermes_orchestrator.residual_dispositions import (
    DECISION_KIND_MISMATCH,
    FOLLOW_UP_SPEC_REQUIRED,
    IDEMPOTENCY_CONFLICT,
    NO_AUTHORIZED_SESSION,
    SCOPE_TRANSFERRED_EVENT,
    DispositionOutcome,
    FollowUpSpec,
    ResidualDispositionRefused,
    ResidualDispositionStore,
    scope_transfer_event_id,
)
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import (
    WorktreeLeaseInput,
    WorktreeLeases,
    dedicated_issue_path,
)

PROJECT = "demo"
ISSUE = "INFRA-900"
FOLLOW_UP_ISSUE = "INFRA-901"
CELL = "cell-1"
SESSION = "session-1"
NOW = "2026-08-01T00:00:00+00:00"
#: INFRA-280: the seat package hash ``_seed_binding`` snapshots and
#: ``compose_issue_target_in`` resolves through ``bound_package_in`` --
#: an arbitrary but fixed sha256-shaped literal, matching
#: ``test_issue_targeting.py``'s own ``PACKAGE`` constant convention.
PACKAGE = "de188bf33145fa8f7b33c3c1187c0af6ef444bb8f85eb1eac7292a71cd2ca018"


class _FakeGit:
    """The worktree primitives ``compose_issue_target_in`` needs to
    adopt an EXISTING lease (INFRA-280/INFRA-294) -- identical in shape
    to ``test_issue_targeting.py``'s own double (duplicated, never
    imported, exactly as that module's own literals are: see its
    ``_REVIEW_SCOPE_RETURNED_EVENT`` comment)."""

    def __init__(self) -> None:
        self.registered: list[str] = []
        self.created: list[tuple[Path, str, str]] = []
        self.branches: dict[str, str] = {}

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return tuple(self.registered)

    def branch(self, path: Path) -> str | None:
        return self.branches.get(str(path.resolve()))

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        return False

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        pass

    def worktree_add_new_branch(
        self, repo_path: Path, path: Path, branch: str, start_point: str
    ) -> None:
        self.created.append((path, branch, start_point))
        path.mkdir(parents=True, exist_ok=True)
        self.registered.append(str(path.resolve()))
        self.branches[str(path.resolve())] = branch

    def worktree_add_branch(self, repo_path: Path, path: Path, branch: str) -> None:
        raise AssertionError("no local branch exists in these tests")


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    return path


@pytest.fixture
def git() -> _FakeGit:
    return _FakeGit()


@pytest.fixture
def collaborators(database: Database, git: _FakeGit, repo: Path) -> dict[str, object]:
    events = EventStore(database)
    queue = QueueService(database, events, registered_projects={PROJECT})
    work_graph = WorkGraphStore(database, events=events)
    assignments = LeadAssignments(database, events=events)
    leases = WorktreeLeases(database, events)
    claims = WorkClaims(database, events=events)
    store = ResidualDispositionStore(
        database,
        events=events,
        queue=queue,
        work_graph=work_graph,
        assignments=assignments,
        leases=leases,
        claims=claims,
        git=git,
        repo_path=repo,
    )
    return {
        "events": events,
        "queue": queue,
        "work_graph": work_graph,
        "assignments": assignments,
        "leases": leases,
        "claims": claims,
        "git": git,
        "repo": repo,
        "store": store,
    }


# --- durable-row seeding helpers -----------------------------------------


def _seed_admitted_issue(
    database: Database,
    *,
    issue_id: str = ISSUE,
    state: str = IssueState.POST_MERGE_ACCEPTANCE.value,
    instruction_id: str = "instruction-1",
) -> None:
    database.execute(
        "INSERT INTO admitted_issues("
        "issue_id, project_key, priority, state, instruction_id, "
        "dependency_ready, overlap_risk, admitted_at, updated_at"
        ") VALUES (?, ?, 2, ?, ?, 1, 0, ?, ?)",
        (issue_id, PROJECT, state, instruction_id, NOW, NOW),
    )


def _seed_project_cell(
    database: Database,
    *,
    cell_id: str = CELL,
    state: str = "active",
    session_id: str | None = SESSION,
    profile_alias: str = "max-a",
    lane_role: str = "development",
) -> None:
    database.execute(
        "INSERT INTO project_cells("
        "cell_id, project_key, state, profile_alias, session_id, lane_role, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (cell_id, PROJECT, state, profile_alias, session_id, lane_role, NOW, NOW),
    )


def _seed_work_claim(
    database: Database,
    *,
    claim_id: str = "claim-1",
    issue_id: str = ISSUE,
    cell_id: str = CELL,
    role: str = "development",
    state: str = "active",
) -> None:
    database.execute(
        "INSERT INTO work_claims("
        "claim_id, project_key, issue_id, cell_id, role, child_lane, "
        "state, opened_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, '', ?, ?, ?)",
        (claim_id, PROJECT, issue_id, cell_id, role, state, NOW, NOW),
    )


def _seed_binding(
    database: Database,
    *,
    cell_id: str = CELL,
    session_id: str = SESSION,
    package_hash: str = PACKAGE,
    generation: int = 1,
) -> None:
    """INFRA-280: the cell's ACTIVE worker generation and its bound seat
    package snapshot -- exactly what ``package_binding.bound_package_in``
    (and so ``compose_issue_target_in``) resolves the composed target's
    ``package_hash``/``seat_generation`` through."""

    database.execute(
        "INSERT INTO worker_bindings("
        "binding_id, cell_id, generation, session_id, profile_alias, "
        "state, bound_at) VALUES (?, ?, ?, ?, 'max-a', 'active', ?)",
        (f"binding-{cell_id}-{generation}", cell_id, generation, session_id, NOW),
    )
    database.execute(
        "INSERT OR IGNORE INTO role_package_snapshots("
        "content_hash, package_id, role, canonical_json, created_at) "
        "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
        (package_hash, NOW),
    )
    database.execute(
        "INSERT INTO seat_package_bindings("
        "seat_id, generation, content_hash, bound_at) VALUES (?, ?, ?, ?)",
        (cell_id, generation, package_hash, NOW),
    )


def _seed_lease(
    database: Database,
    events: EventStore,
    git: _FakeGit,
    repo: Path,
    *,
    issue_id: str = ISSUE,
    project_key: str = PROJECT,
    writer_role: str = "fable",
) -> str:
    """INFRA-280: the issue's live worktree lease at its canonical
    dedicated checkout, registered with the ``git`` double so
    ``compose_issue_target_in``'s existing-lease validation adopts it
    -- mirrors ``test_issue_targeting.py``'s ``_seed_same_scope_returned_
    issue`` lease-seeding half. Returns the lease id."""

    leases = WorktreeLeases(database, events)
    branch = f"feature/{issue_id.lower()}"
    path = dedicated_issue_path(repo, issue_id)
    path.mkdir(parents=True, exist_ok=True)
    git.registered.append(str(path.resolve()))
    git.branches[str(path.resolve())] = branch
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=project_key,
            issue_id=issue_id,
            repo_path=str(repo),
            path=str(path),
            branch=branch,
            remote="origin",
        )
    )
    if writer_role == "sol":
        leases.transfer_writer(
            lease.lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="thr_legacy:1",
            observed_head="d" * 40,
            tree_clean=True,
            submitted_candidate_sha="d" * 40,
        )
    return lease.lease_id


def _seed_composable_target(
    database: Database,
    events: EventStore,
    git: _FakeGit,
    repo: Path,
    *,
    issue_id: str = ISSUE,
    project_key: str = PROJECT,
    cell_id: str = CELL,
    session_id: str = SESSION,
    profile_alias: str = "max-a",
    writer_role: str = "fable",
) -> str:
    """INFRA-280: the seat package binding, active profile lease, and
    live Fable worktree lease every same_scope-composes-successfully
    test needs ON TOP OF ``_seed_admitted_issue``/``_seed_project_cell``
    -- everything ``compose_issue_target_in``'s own
    ``_prove_live_development_cell`` requires that the old bare
    ``LeadAssignments.publish_in`` call never did. Returns the lease
    id."""

    database.execute(
        "INSERT INTO profile_leases("
        "profile_alias, project_key, state, lane_role, acquired_at) "
        "VALUES (?, ?, 'active', 'development', ?)",
        (profile_alias, project_key, NOW),
    )
    _seed_binding(database, cell_id=cell_id, session_id=session_id)
    return _seed_lease(
        database,
        events,
        git,
        repo,
        issue_id=issue_id,
        project_key=project_key,
        writer_role=writer_role,
    )


def _event_count(database: Database, *, event_type: str) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


# --- acceptance 2: same_scope wakes the live cell -------------------------


def test_same_scope_publishes_assignment_and_returns_to_in_development(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    _seed_project_cell(database)
    _seed_work_claim(database)
    lease_id = _seed_composable_target(
        database, collaborators["events"], collaborators["git"], collaborators["repo"]
    )
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={"note": "keep going"}
    )
    with database.transaction() as connection:
        outcome = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-same-scope-1",
            brief="please finish the residual review comments",
        )

    assert outcome.replayed is False
    assert outcome.assignment is not None
    assert outcome.assignment.issue_id == ISSUE
    assert outcome.assignment.cell_id == CELL
    assert outcome.assignment.session_id == SESSION
    assert outcome.assignment.instruction_body == (
        "please finish the residual review comments"
    )
    assert outcome.record.disposition == "same_scope"
    assert outcome.record.assignment_id == outcome.assignment.assignment_id
    # INFRA-280: the packet is now composed through ``compose_issue_
    # target_in`` -- it carries the full package/generation/lease/claim
    # links, never the bare project/issue/cell/session/instruction shape
    # the old duplicate ``publish_in`` call used to leave behind.
    assert outcome.assignment.package_hash == PACKAGE
    assert outcome.assignment.seat_generation == 1
    assert outcome.assignment.worktree_lease_id == lease_id
    assert outcome.assignment.work_claim_id is not None
    assert outcome.assignment.instruction_id.startswith("residual-same-scope:")

    rows = database.execute(
        "SELECT * FROM lead_assignments WHERE issue_id = ?", (ISSUE,)
    ).fetchall()
    assert len(rows) == 1
    assert str(rows[0]["session_id"]) == SESSION
    assert str(rows[0]["instruction_body"]) == (
        "please finish the residual review comments"
    )

    issue_row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ).fetchone()
    assert str(issue_row["state"]) == IssueState.IN_DEVELOPMENT.value

    assert _event_count(database, event_type="residual_disposition.applied") == 1


def test_same_scope_refuses_without_live_cell(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    # No project_cells row at all -- nothing live to wake.
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with (
        pytest.raises(ResidualDispositionRefused) as excinfo,
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-same-scope-refused",
        )
    assert excinfo.value.reason == NO_AUTHORIZED_SESSION

    assert (
        database.scalar("SELECT count(*) FROM residual_dispositions") == 0
    )
    assert database.scalar("SELECT count(*) FROM lead_assignments") == 0
    assert _event_count(database, event_type="residual_disposition.applied") == 0

    issue_row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ).fetchone()
    assert str(issue_row["state"]) == IssueState.POST_MERGE_ACCEPTANCE.value


def test_same_scope_refuses_without_assignments_collaborator(
    database: Database,
) -> None:
    _seed_admitted_issue(database)
    _seed_project_cell(database)
    events = EventStore(database)
    queue = QueueService(database, events, registered_projects={PROJECT})
    work_graph = WorkGraphStore(database, events=events)
    store = ResidualDispositionStore(
        database, events=events, queue=queue, work_graph=work_graph
    )
    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with (
        pytest.raises(ResidualDispositionRefused) as excinfo,
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-no-assignments",
        )
    assert excinfo.value.reason == NO_AUTHORIZED_SESSION
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0


# --- acceptance 3: new_scope admits and links a follow-up -----------------


def test_new_scope_admits_follow_up_and_links_work_graph(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="new_scope",
        decided_by="operator-1",
        evidence={"note": "split off"},
        follow_up_issue_id=FOLLOW_UP_ISSUE,
    )
    follow_up = FollowUpSpec(
        issue_id=FOLLOW_UP_ISSUE,
        title="Follow-up work",
        priority=2,
        node_id="roadmap:follow-up-1",
        deliverable="a fix",
    )
    with database.transaction() as connection:
        outcome = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-new-scope-1",
            follow_up=follow_up,
        )

    assert outcome.replayed is False
    assert outcome.assignment is None
    assert outcome.record.disposition == "new_scope"
    assert outcome.record.follow_up_issue_id == FOLLOW_UP_ISSUE
    assert outcome.record.follow_up_node_id == "roadmap:follow-up-1"

    admitted_row = database.execute(
        "SELECT * FROM admitted_issues WHERE issue_id = ?", (FOLLOW_UP_ISSUE,)
    ).fetchone()
    assert admitted_row is not None
    assert str(admitted_row["state"]) == IssueState.QUEUED.value

    node_row = database.execute(
        "SELECT * FROM work_nodes WHERE node_id = ?", ("roadmap:follow-up-1",)
    ).fetchone()
    assert node_row is not None
    assert str(node_row["issue_id"]) == FOLLOW_UP_ISSUE

    edge_row = database.execute(
        "SELECT * FROM work_edges WHERE from_node = ? AND to_node = ?",
        (issue_node_id(ISSUE), "roadmap:follow-up-1"),
    ).fetchone()
    assert edge_row is not None

    # The parent issue's own state is untouched -- Done is the caller's
    # job (slice D), not this module's.
    parent_row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ).fetchone()
    assert str(parent_row["state"]) == IssueState.POST_MERGE_ACCEPTANCE.value


def test_new_scope_admission_failure_rolls_back_everything(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    # Pre-admit the follow-up issue so the queue refuses re-admission.
    _seed_admitted_issue(
        database, issue_id=FOLLOW_UP_ISSUE, instruction_id="instruction-existing"
    )
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="new_scope",
        decided_by="operator-1",
        evidence={},
        follow_up_issue_id=FOLLOW_UP_ISSUE,
    )
    follow_up = FollowUpSpec(
        issue_id=FOLLOW_UP_ISSUE,
        title="Follow-up work",
        priority=2,
        node_id="roadmap:follow-up-2",
    )
    with (
        pytest.raises(AdmissionDenied),
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-new-scope-rollback",
            follow_up=follow_up,
        )

    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0
    node_row = database.execute(
        "SELECT * FROM work_nodes WHERE node_id = ?", ("roadmap:follow-up-2",)
    ).fetchone()
    assert node_row is None
    assert _event_count(database, event_type="residual_disposition.applied") == 0


def test_new_scope_refuses_without_follow_up_spec(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="new_scope",
        decided_by="operator-1",
        evidence={},
        follow_up_issue_id=FOLLOW_UP_ISSUE,
    )
    with (
        pytest.raises(ResidualDispositionRefused) as excinfo,
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-new-scope-no-spec",
        )
    assert excinfo.value.reason == FOLLOW_UP_SPEC_REQUIRED
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0


def test_new_scope_refuses_on_follow_up_issue_id_mismatch(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="new_scope",
        decided_by="operator-1",
        evidence={},
        follow_up_issue_id=FOLLOW_UP_ISSUE,
    )
    follow_up = FollowUpSpec(
        issue_id="INFRA-999",
        title="Different issue",
        priority=2,
        node_id="roadmap:mismatch",
    )
    with (
        pytest.raises(ResidualDispositionRefused) as excinfo,
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-mismatch",
            follow_up=follow_up,
        )
    assert excinfo.value.reason == DECISION_KIND_MISMATCH
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0


# --- acceptance 4: obsolete records evidence and reason -------------------


def test_obsolete_records_evidence_and_reason(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="obsolete",
        decided_by="operator-1",
        evidence={"predicate": "manually verified"},
    )
    with database.transaction() as connection:
        outcome = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-obsolete-1",
            reason="stale review row from an abandoned branch",
        )

    assert outcome.replayed is False
    assert outcome.assignment is None
    assert outcome.record.disposition == "obsolete"
    assert outcome.record.evidence == {"predicate": "manually verified"}
    assert outcome.record.reason == "stale review row from an abandoned branch"

    assert _event_count(database, event_type="residual_disposition.applied") == 1


# --- acceptance 6: idempotent replay ---------------------------------------


def test_replaying_same_idempotency_key_is_a_pure_noop(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    _seed_project_cell(database)
    _seed_composable_target(
        database, collaborators["events"], collaborators["git"], collaborators["repo"]
    )
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with database.transaction() as connection:
        first = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-replay-1",
            brief="brief text",
        )
    assert first.replayed is False

    with database.transaction() as connection:
        second = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-replay-1",
            brief="brief text",
        )
    assert second.replayed is True
    assert second.assignment is None
    assert second.record.disposition_id == first.record.disposition_id

    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 1
    assert database.scalar("SELECT count(*) FROM lead_assignments") == 1
    assert _event_count(database, event_type="residual_disposition.applied") == 1


def test_different_idempotency_key_records_a_second_disposition(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    first_decision = ResidualDecision(
        kind="obsolete", decided_by="operator-1", evidence={"a": "1"}
    )
    with database.transaction() as connection:
        first = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=first_decision,
            idempotency_key="idem-a",
            reason="first",
        )

    second_decision = ResidualDecision(
        kind="obsolete", decided_by="operator-1", evidence={"b": "2"}
    )
    with database.transaction() as connection:
        second = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=second_decision,
            idempotency_key="idem-b",
            reason="second",
        )

    assert first.record.disposition_id != second.record.disposition_id
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 2

    latest = store.latest_applied(database, project_key=PROJECT, issue_id=ISSUE)
    assert latest is not None
    assert latest.disposition_id == second.record.disposition_id
    assert latest.reason == "second"


def test_decision_kind_mismatch_for_empty_decided_by(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(kind="obsolete", decided_by="   ", evidence={"a": "1"})
    with (
        pytest.raises(ResidualDispositionRefused) as excinfo,
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-empty-decider",
        )
    assert excinfo.value.reason == DECISION_KIND_MISMATCH
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0


def test_disposition_outcome_is_exported() -> None:
    # A thin smoke test that the public dataclass name is importable and
    # shaped as documented in the contract.
    assert DispositionOutcome.__dataclass_fields__.keys() == {
        "record",
        "replayed",
        "assignment",
    }


# =====================================================================
# Reviewer correction, packet 2: coverage binding is persisted on the
# durable row.
# =====================================================================


def test_apply_in_persists_the_exact_covered_residual_inventory(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    _seed_work_claim(database, claim_id="claim-1")
    _seed_work_claim(database, claim_id="claim-2", cell_id="cell-2")
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="obsolete", decided_by="operator-1", evidence={"predicate": "checked"}
    )
    with database.transaction() as connection:
        outcome = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-coverage-1",
            reason="stale",
        )

    assert [item["identity"] for item in outcome.record.covered_residuals] == [
        "claim-1",
        "claim-2",
    ]
    assert all(item["kind"] == "claim" for item in outcome.record.covered_residuals)
    assert outcome.record.inventory_fingerprint
    assert outcome.record.request_fingerprint
    row = database.execute(
        "SELECT covered_residuals_json, inventory_fingerprint, "
        "request_fingerprint FROM residual_dispositions WHERE "
        "idempotency_key = 'idem-coverage-1'"
    ).fetchone()
    assert row["inventory_fingerprint"] == outcome.record.inventory_fingerprint
    assert row["request_fingerprint"] == outcome.record.request_fingerprint
    assert "claim-1" in str(row["covered_residuals_json"])


# =====================================================================
# Reviewer correction, packet 3: writer-return-before-continuation.
# =====================================================================


def test_same_scope_refuses_writer_not_returned_with_zero_effects(
    database: Database,
) -> None:
    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    _seed_admitted_issue(database)
    _seed_project_cell(database)
    events = EventStore(database)
    queue = QueueService(database, events, registered_projects={PROJECT})
    work_graph = WorkGraphStore(database, events=events)
    assignments = LeadAssignments(database, events=events)
    leases = WorktreeLeases(database, events)
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id=ISSUE,
            repo_path="/repo/demo",
            path="/repo/demo-infra-900",
            branch="feature/infra-900",
            remote="origin",
        )
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_role = 'sol', "
            "submitted_candidate_sha = 'c' || '0' * 39 WHERE lease_id = ?",
            (lease.lease_id,),
        )
    store = ResidualDispositionStore(
        database,
        events=events,
        queue=queue,
        work_graph=work_graph,
        assignments=assignments,
        worktrees=leases,
    )
    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with (
        pytest.raises(ResidualDispositionRefused) as excinfo,
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-writer-not-returned",
        )
    from hermes_orchestrator.residual_dispositions import WRITER_NOT_RETURNED

    assert excinfo.value.reason == WRITER_NOT_RETURNED
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0
    assert database.scalar("SELECT count(*) FROM lead_assignments") == 0


def test_same_scope_proceeds_when_writer_already_fable(
    database: Database, git: _FakeGit, repo: Path
) -> None:
    _seed_admitted_issue(database)
    _seed_project_cell(database)
    events = EventStore(database)
    queue = QueueService(database, events, registered_projects={PROJECT})
    work_graph = WorkGraphStore(database, events=events)
    assignments = LeadAssignments(database, events=events)
    leases = WorktreeLeases(database, events)
    claims = WorkClaims(database, events=events)
    _seed_composable_target(database, events, git, repo, writer_role="fable")
    store = ResidualDispositionStore(
        database,
        events=events,
        queue=queue,
        work_graph=work_graph,
        assignments=assignments,
        worktrees=leases,
        leases=leases,
        claims=claims,
        git=git,
        repo_path=repo,
    )
    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with database.transaction() as connection:
        outcome = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-writer-already-fable",
        )
    assert outcome.record.disposition == "same_scope"
    assert outcome.assignment is not None
    assert outcome.assignment.package_hash == PACKAGE
    assert outcome.assignment.worktree_lease_id is not None


# =====================================================================
# Reviewer correction, packet 6: same_scope routes only to an
# authorized development lane.
# =====================================================================


@dataclass(frozen=True, slots=True)
class _FakeAuthorizedKinds:
    kinds: tuple[str, ...]

    def authorized_assignment_kinds(
        self, project_key: str, lane_role: str
    ) -> tuple[str, ...]:
        return self.kinds


def test_same_scope_refuses_with_only_an_active_harness_cell(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    _seed_project_cell(database, cell_id="cell-harness", lane_role=HARNESS_LANE)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with (
        pytest.raises(ResidualDispositionRefused) as excinfo,
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-only-harness",
        )
    assert excinfo.value.reason == NO_AUTHORIZED_SESSION
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0
    assert database.scalar("SELECT count(*) FROM lead_assignments") == 0
    issue_row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ).fetchone()
    assert str(issue_row["state"]) == IssueState.POST_MERGE_ACCEPTANCE.value


def test_same_scope_fallback_selects_the_development_cell_over_harness(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    _seed_project_cell(database, cell_id="cell-harness", lane_role=HARNESS_LANE)
    _seed_project_cell(
        database, cell_id="cell-dev", session_id="session-dev", lane_role="development"
    )
    _seed_composable_target(
        database,
        collaborators["events"],
        collaborators["git"],
        collaborators["repo"],
        cell_id="cell-dev",
        session_id="session-dev",
    )
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with database.transaction() as connection:
        outcome = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-harness-and-dev",
        )
    assert outcome.assignment is not None
    assert outcome.assignment.cell_id == "cell-dev"
    assert outcome.assignment.session_id == "session-dev"


def test_same_scope_claim_pointing_at_harness_lane_is_rejected_falls_back(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_project_cell(database, cell_id="cell-harness", lane_role=HARNESS_LANE)
    _seed_project_cell(
        database, cell_id="cell-dev", session_id="session-dev", lane_role="development"
    )
    _seed_admitted_issue(database)
    # The issue's active claim names the ineligible HARNESS cell.
    _seed_work_claim(database, cell_id="cell-harness", role="harness")
    _seed_composable_target(
        database,
        collaborators["events"],
        collaborators["git"],
        collaborators["repo"],
        cell_id="cell-dev",
        session_id="session-dev",
    )
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with database.transaction() as connection:
        outcome = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-claim-ineligible-lane",
        )
    assert outcome.assignment is not None
    assert outcome.assignment.cell_id == "cell-dev"


def test_same_scope_refuses_when_topology_does_not_authorize_product_implementation(
    database: Database,
) -> None:
    _seed_admitted_issue(database)
    _seed_project_cell(database)
    events = EventStore(database)
    queue = QueueService(database, events, registered_projects={PROJECT})
    work_graph = WorkGraphStore(database, events=events)
    assignments = LeadAssignments(database, events=events)
    store = ResidualDispositionStore(
        database,
        events=events,
        queue=queue,
        work_graph=work_graph,
        assignments=assignments,
        roles=_FakeAuthorizedKinds(kinds=()),
    )
    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with (
        pytest.raises(ResidualDispositionRefused) as excinfo,
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-kind-not-authorized",
        )
    assert excinfo.value.reason == NO_AUTHORIZED_SESSION
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0
    assert database.scalar("SELECT count(*) FROM lead_assignments") == 0


def test_same_scope_publishes_when_topology_authorizes_product_implementation(
    database: Database, git: _FakeGit, repo: Path
) -> None:
    _seed_admitted_issue(database)
    _seed_project_cell(database)
    events = EventStore(database)
    queue = QueueService(database, events, registered_projects={PROJECT})
    work_graph = WorkGraphStore(database, events=events)
    assignments = LeadAssignments(database, events=events)
    _seed_composable_target(database, events, git, repo)
    store = ResidualDispositionStore(
        database,
        events=events,
        queue=queue,
        work_graph=work_graph,
        assignments=assignments,
        roles=_FakeAuthorizedKinds(kinds=(PRODUCT_IMPLEMENTATION,)),
        leases=WorktreeLeases(database, events),
        claims=WorkClaims(database, events=events),
        git=git,
        repo_path=repo,
    )
    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with database.transaction() as connection:
        outcome = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-kind-authorized",
        )
    assert outcome.assignment is not None


# =====================================================================
# Reviewer correction, packet 7: idempotency requires BOTH the key and
# the request fingerprint to match.
# =====================================================================


def test_replaying_key_with_a_different_issue_is_a_typed_conflict(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    _seed_admitted_issue(database, issue_id=FOLLOW_UP_ISSUE, instruction_id="i2")
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="obsolete", decided_by="operator-1", evidence={"a": "1"}
    )
    with database.transaction() as connection:
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-shared-key",
            reason="first",
        )

    with (
        pytest.raises(ResidualDispositionRefused) as excinfo,
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=FOLLOW_UP_ISSUE,
            decision=decision,
            idempotency_key="idem-shared-key",
            reason="first",
        )
    assert excinfo.value.reason == IDEMPOTENCY_CONFLICT
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 1


def test_replaying_key_with_a_different_brief_is_a_typed_conflict(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    _seed_project_cell(database)
    _seed_composable_target(
        database, collaborators["events"], collaborators["git"], collaborators["repo"]
    )
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with database.transaction() as connection:
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-brief-changed",
            brief="first brief",
        )

    with (
        pytest.raises(ResidualDispositionRefused) as excinfo,
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-brief-changed",
            brief="a materially different brief",
        )
    assert excinfo.value.reason == IDEMPOTENCY_CONFLICT
    assert database.scalar("SELECT count(*) FROM lead_assignments") == 1


def test_replaying_key_with_a_different_follow_up_is_a_typed_conflict(
    database: Database, collaborators: dict[str, object]
) -> None:
    _seed_admitted_issue(database)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="new_scope",
        decided_by="operator-1",
        evidence={},
        follow_up_issue_id=FOLLOW_UP_ISSUE,
    )
    follow_up = FollowUpSpec(
        issue_id=FOLLOW_UP_ISSUE,
        title="Follow-up work",
        priority=2,
        node_id="roadmap:follow-up-fp-1",
    )
    with database.transaction() as connection:
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-follow-up-changed",
            follow_up=follow_up,
        )

    different_follow_up = FollowUpSpec(
        issue_id=FOLLOW_UP_ISSUE,
        title="A completely different title",
        priority=2,
        node_id="roadmap:follow-up-fp-1",
    )
    with (
        pytest.raises(ResidualDispositionRefused) as excinfo,
        database.transaction() as connection,
    ):
        store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-follow-up-changed",
            follow_up=different_follow_up,
        )
    assert excinfo.value.reason == IDEMPOTENCY_CONFLICT
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 1


def test_replaying_same_scope_request_is_noop_after_its_own_side_effect(
    database: Database, collaborators: dict[str, object]
) -> None:
    """The disposition's OWN effect (a fresh assignment) durably changes
    the issue's live residual inventory -- an exact replay must still be
    recognized as one, never a false idempotency conflict."""

    _seed_admitted_issue(database)
    _seed_project_cell(database)
    _seed_composable_target(
        database, collaborators["events"], collaborators["git"], collaborators["repo"]
    )
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with database.transaction() as connection:
        first = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-exact-replay",
            brief="same brief",
        )
    assert first.replayed is False

    with database.transaction() as connection:
        second = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-exact-replay",
            brief="same brief",
        )
    assert second.replayed is True
    assert second.record.disposition_id == first.record.disposition_id
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 1
    assert database.scalar("SELECT count(*) FROM lead_assignments") == 1


# --- INFRA-349: an obsolete disposition's own follow-on ``queue.complete``
# completes the bound roadmap node too, with no ``work-graph set-state`` ---


def test_obsolete_disposition_then_queue_complete_settles_the_bound_node(
    database: Database, collaborators: dict[str, object]
) -> None:
    """Mirrors ``cli._completion_dispose``'s own two-transaction sequence
    for ``obsolete``/``new_scope``: this store's ``apply_in`` durably
    records the disposition FIRST (unchanged by INFRA-349 -- it never
    touches ``work_nodes``, see the module docstring), then the parent's
    own ``queue.complete`` (a SEPARATE transaction) is what completes
    both the issue AND -- through ``graph_lifecycle.complete_bound_node_in``,
    the ONE shared helper every completion path now calls -- the roadmap
    node bound to it. Before INFRA-349 this second write never happened;
    the production fixture recorded exactly that gap (a disposition
    settled the issue while its bound node stayed ``planned`` forever)."""

    _seed_admitted_issue(database, state=IssueState.QUEUED.value)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]
    queue: QueueService = collaborators["queue"]  # type: ignore[assignment]
    work_graph: WorkGraphStore = collaborators["work_graph"]  # type: ignore[assignment]

    work_graph.upsert_node(
        node_id="roadmap:bound", project_key=PROJECT, title="Bound", issue_id=ISSUE
    )
    bind_node(
        database,
        node_id="roadmap:bound",
        execution_node=f"issue:{ISSUE}",
        completion={"kind": "manual"},
        expected_revision=0,
        now=datetime.fromisoformat(NOW),
    )

    decision = ResidualDecision(
        kind="obsolete",
        decided_by="operator-1",
        evidence={"predicate": "verified PR274/runtime76"},
    )
    with database.transaction() as connection:
        outcome = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="idem-obsolete-node",
            reason="stale residual, verified obsolete",
        )
    assert outcome.record.disposition == "obsolete"
    # ``apply_in`` itself never touches ``work_nodes`` -- the node is
    # still exactly as bound, unaffected by the disposition write alone.
    assert (
        database.scalar(
            "SELECT state FROM work_nodes WHERE node_id='roadmap:bound'"
        )
        == "planned"
    )

    completed = queue.complete(
        ISSUE,
        reason="residual disposition obsolete",
        evidence=outcome.record.disposition_id,
    )
    assert completed.state is IssueState.DONE
    assert (
        database.scalar(
            "SELECT state FROM work_nodes WHERE node_id='roadmap:bound'"
        )
        == "done"
    )


# --- INFRA-361 (Sol correction e2327a29): scope-transfer provenance -------


def _seed_review_custody(
    database: Database,
    *,
    issue_id: str = ISSUE,
    event_id: str = "evt-custody-1",
    candidate_sha: str = "c" * 40,
    verdict_json: str = '{"verdict": "corrections_required"}',
) -> str:
    """One candidate of ``issue_id`` in EXACT review custody: a
    ``delivered`` wake AND a still-``submitted`` verdict, the two durable
    facts ``review_custody.outstanding_review_custody_in`` reads.

    Seeded the way this module seeds every other durable row (see the
    module docstring); driving a whole reviewer turn belongs to
    ``tests/test_merger_turns.py``, which proves the same provenance
    through the full production flow. Returns the verdict's sha256
    digest.
    """

    database.execute(
        "INSERT INTO wake_deliveries(project_key, event_id, status, issue_id, "
        "candidate_sha, base_sha, branch, manifest_path, manifest_digest, "
        "manifest_device, manifest_inode, manifest_size, manifest_mtime_ns, "
        "manifest_mode, state, attempts, created_at, updated_at) VALUES "
        "(?, ?, 'FABLE_READY', ?, ?, ?, 'feature/x', ?, ?, 1, 1, 1, 1, 1, "
        "'delivered', 0, ?, ?)",
        (
            PROJECT,
            event_id,
            issue_id,
            candidate_sha,
            "b" * 40,
            f"/tmp/{event_id}.json",
            "d" * 64,
            NOW,
            NOW,
        ),
    )
    database.execute(
        "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
        "candidate_sha, reviewed_thread_id, reviewed_generation, "
        "verdict_json, state, created_at, updated_at) VALUES "
        "(?, ?, ?, ?, 'thr_legacy', 1, ?, 'submitted', ?, ?)",
        (event_id, PROJECT, issue_id, candidate_sha, verdict_json, NOW, NOW),
    )
    return hashlib.sha256(verdict_json.encode("utf-8")).hexdigest()


def _apply_new_scope(
    database: Database,
    store: ResidualDispositionStore,
    *,
    idempotency_key: str,
    follow_up_issue_id: str = FOLLOW_UP_ISSUE,
    node_id: str = "roadmap:follow-up-1",
) -> DispositionOutcome:
    with database.transaction() as connection:
        return store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=ResidualDecision(
                kind="new_scope",
                decided_by="operator-1",
                evidence={"note": "split off"},
                follow_up_issue_id=follow_up_issue_id,
            ),
            idempotency_key=idempotency_key,
            follow_up=FollowUpSpec(
                issue_id=follow_up_issue_id,
                title="Follow-up work",
                priority=2,
                node_id=node_id,
                deliverable="a fix",
            ),
        )


def test_new_scope_journals_the_reviewed_custody_it_moved_scope_away_from(
    database: Database, collaborators: dict[str, object]
) -> None:
    """INFRA-361 (Sol correction e2327a29, packet 2): the durable linkage
    ``residual_dispositions`` itself does not carry.

    Applying a ``new_scope`` transfer while a candidate is in exact
    review custody journals, on the SAME transaction as the disposition
    row, which wake, candidate, verdict document and review the transfer
    moved the scope away from. That event is what
    ``ReviewService.recover_submitted_verdict`` proves a moved-scope
    disposal against -- it never selects a transfer by issue and
    timestamp.
    """

    _seed_admitted_issue(database)
    digest = _seed_review_custody(database)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    outcome = _apply_new_scope(database, store, idempotency_key="idem-new-scope-1")
    disposition_id = outcome.record.disposition_id

    payload = json.loads(
        str(
            database.scalar(
                "SELECT payload_json FROM events WHERE event_id = ?",
                (scope_transfer_event_id(disposition_id),),
            )
        )
    )
    assert payload["project_key"] == PROJECT
    assert payload["issue_id"] == ISSUE
    assert payload["disposition_id"] == disposition_id
    assert payload["follow_up_issue_id"] == FOLLOW_UP_ISSUE
    assert payload["custody"] == [
        {
            "event_id": "evt-custody-1",
            "candidate_sha": "c" * 40,
            "wake_state": "delivered",
            "verdict_state": "submitted",
            "verdict_digest": digest,
            # No ``reviews`` row exists yet: the verdict is submitted and
            # unsettled, so ``record_verdict_in`` has not run.
            "review_id": None,
        }
    ]
    row = database.execute(
        "SELECT aggregate_type, aggregate_id, event_type FROM events "
        "WHERE event_id = ?",
        (scope_transfer_event_id(disposition_id),),
    ).fetchone()
    assert str(row["event_type"]) == SCOPE_TRANSFERRED_EVENT
    assert str(row["aggregate_type"]) == "residual_disposition"
    assert str(row["aggregate_id"]) == disposition_id

    # A replayed idempotency key is still a pure no-op: the deterministic
    # event id means no second provenance record is ever written.
    replay = _apply_new_scope(database, store, idempotency_key="idem-new-scope-1")
    assert replay.replayed is True
    assert _event_count(database, event_type=SCOPE_TRANSFERRED_EVENT) == 1


def test_new_scope_without_review_custody_records_an_empty_binding(
    database: Database, collaborators: dict[str, object]
) -> None:
    """A transfer applied while NOTHING is in review custody durably says
    so -- ``custody: []``.

    That positive statement is what makes a historical transfer provably
    unable to authorize disposal of a verdict submitted later: the
    recovery refuses ``transfer_provenance_missing`` rather than reading
    the row's mere existence as proof the scope moved.
    """

    _seed_admitted_issue(database)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    outcome = _apply_new_scope(database, store, idempotency_key="idem-new-scope-2")
    payload = json.loads(
        str(
            database.scalar(
                "SELECT payload_json FROM events WHERE event_id = ?",
                (scope_transfer_event_id(outcome.record.disposition_id),),
            )
        )
    )
    assert payload["custody"] == []


def test_obsolete_disposition_journals_no_scope_transfer(
    database: Database, collaborators: dict[str, object]
) -> None:
    """Only ``new_scope`` transfers scope, so only ``new_scope`` records
    provenance: an ``obsolete`` disposition writes no
    ``residual_disposition.scope_transferred`` event and can therefore
    never be named as a transfer."""

    _seed_admitted_issue(database)
    _seed_review_custody(database)
    store: ResidualDispositionStore = collaborators["store"]  # type: ignore[assignment]

    with database.transaction() as connection:
        outcome = store.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=ResidualDecision(
                kind="obsolete",
                decided_by="operator-1",
                evidence={"note": "no longer blocking"},
            ),
            idempotency_key="idem-obsolete-provenance",
            reason="superseded",
        )

    assert _event_count(database, event_type=SCOPE_TRANSFERRED_EVENT) == 0
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_id = ?",
            (scope_transfer_event_id(outcome.record.disposition_id),),
        )
        == 0
    )
