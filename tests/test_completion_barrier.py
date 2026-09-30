"""Tests for the completion barrier (INFRA-274, slice D1).

Two layers are exercised: :class:`CompletionBarrier` itself against a
real, migrated ``Database`` and real collaborators (mirroring
``tests/test_residual_dispositions.py``'s seeding style), and its
wiring into ``ReviewService._project_after_merge`` and
``QueueService.complete`` through the SAME local composition of the
full merge flow ``tests/test_reviews.py`` reuses
(``tests.integration.test_codex_merge_acceptance.Acceptance``), so the
after-merge choke point is proven end to end rather than mocked.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.completion_barrier import (
    SCOPE_REQUIRED_EVENT,
    UNCOVERED_RESIDUALS,
    CompletionBarrier,
    CompletionRefused,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import bind_node_in
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.project_work_graph import WorkGraphStore
from hermes_orchestrator.queue import QueueService, ScopeRequired
from hermes_orchestrator.residual_completion import (
    DECIDER_REQUIRED,
    EVIDENCE_REQUIRED,
    FOLLOW_UP_REQUIRED,
    ResidualDecision,
)
from hermes_orchestrator.residual_dispositions import (
    WRITER_NOT_RETURNED,
    FollowUpSpec,
    ResidualDispositionRefused,
    ResidualDispositionStore,
)
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.integration.test_codex_merge_acceptance import GOOD, NOW, Acceptance

PROJECT = "demo"
ISSUE = "INFRA-900"
FOLLOW_UP_ISSUE = "INFRA-901"
CELL = "cell-1"
STAMP = "2026-08-01T00:00:00+00:00"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def collaborators(database: Database) -> dict[str, Any]:
    events = EventStore(database)
    queue = QueueService(database, events, registered_projects={PROJECT})
    work_graph = WorkGraphStore(database, events=events)
    assignments = LeadAssignments(database, events=events)
    dispositions = ResidualDispositionStore(
        database,
        events=events,
        queue=queue,
        work_graph=work_graph,
        assignments=assignments,
    )
    barrier = CompletionBarrier(database, events=events, dispositions=dispositions)
    return {
        "events": events,
        "queue": queue,
        "work_graph": work_graph,
        "assignments": assignments,
        "dispositions": dispositions,
        "barrier": barrier,
    }


# --- durable-row seeding helpers -------------------------------------------


def _seed_admitted_issue(
    database: Database,
    *,
    issue_id: str = ISSUE,
    project_key: str = PROJECT,
    state: str = IssueState.IN_DEVELOPMENT.value,
    instruction_id: str = "instruction-1",
) -> None:
    database.execute(
        "INSERT INTO admitted_issues("
        "issue_id, project_key, priority, state, instruction_id, "
        "dependency_ready, overlap_risk, admitted_at, updated_at"
        ") VALUES (?, ?, 2, ?, ?, 1, 0, ?, ?)",
        (issue_id, project_key, state, instruction_id, STAMP, STAMP),
    )


def _seed_project_cell(
    database: Database,
    *,
    project_key: str = PROJECT,
    cell_id: str = CELL,
    state: str = "active",
    session_id: str = "session-1",
    profile_alias: str = "max-a",
) -> None:
    database.execute(
        "INSERT INTO project_cells("
        "cell_id, project_key, state, profile_alias, session_id, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (cell_id, project_key, state, profile_alias, session_id, STAMP, STAMP),
    )


def _seed_claim(
    database: Database,
    *,
    issue_id: str = ISSUE,
    project_key: str = PROJECT,
    claim_id: str = "claim-1",
    cell_id: str = CELL,
    state: str = "active",
) -> None:
    database.execute(
        "INSERT INTO work_claims("
        "claim_id, project_key, issue_id, cell_id, role, child_lane, state, "
        "opened_at, updated_at"
        ") VALUES (?, ?, ?, ?, 'development', '', ?, ?, ?)",
        (claim_id, project_key, issue_id, cell_id, state, STAMP, STAMP),
    )


def _event_count(database: Database, event_type: str) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


def _completion_held_count(database: Database, *, issue_id: str = "ENG-9") -> int:
    """INFRA-322: the durable ``completion_held`` marker exists whether
    the hold originated in the completion barrier's own ``scope_required``
    or in the terminal ownership finalizer's ``ownership_held:<code>`` --
    tests assert on this durable effect rather than on which component
    wrote it."""

    return int(
        database.scalar(
            "SELECT count(*) FROM external_effects WHERE adapter = "
            "'completion_barrier' AND operation = 'completion_held' "
            "AND target = ?",
            (issue_id,),
        )
    )


# =====================================================================
# CompletionBarrier.check_in
# =====================================================================


def test_check_in_done_with_no_residuals(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database)
    barrier: CompletionBarrier = collaborators["barrier"]

    with database.transaction() as connection:
        verdict = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)

    assert verdict.result == "done"
    assert verdict.disposition is None
    assert verdict.inventory.is_clear is True
    assert _event_count(database, SCOPE_REQUIRED_EVENT) == 0


def test_check_in_holds_with_blocking_residual_and_dedupes_the_event(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database)
    _seed_claim(database)
    barrier: CompletionBarrier = collaborators["barrier"]

    with database.transaction() as connection:
        first = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)
    assert first.result == "scope_required"
    assert first.disposition is None
    assert len(first.inventory.blocking) == 1
    assert first.inventory.blocking[0].kind == "claim"
    assert _event_count(database, SCOPE_REQUIRED_EVENT) == 1

    # Acceptance 6 (barrier half): a replay against the SAME blocking
    # inventory writes no second event and reports the same verdict.
    with database.transaction() as connection:
        second = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)
    assert second.result == "scope_required"
    assert _event_count(database, SCOPE_REQUIRED_EVENT) == 1


def test_check_in_appends_a_second_event_for_a_different_blocking_set(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database)
    _seed_claim(database, claim_id="claim-1")
    barrier: CompletionBarrier = collaborators["barrier"]

    with database.transaction() as connection:
        barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)
    assert _event_count(database, SCOPE_REQUIRED_EVENT) == 1

    _seed_claim(database, claim_id="claim-2", cell_id="cell-2")
    with database.transaction() as connection:
        barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)
    assert _event_count(database, SCOPE_REQUIRED_EVENT) == 2


def test_check_in_same_scope_after_applied_disposition(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database, state=IssueState.POST_MERGE_ACCEPTANCE.value)
    _seed_claim(database)
    _seed_project_cell(database)
    barrier: CompletionBarrier = collaborators["barrier"]
    dispositions: ResidualDispositionStore = collaborators["dispositions"]

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with database.transaction() as connection:
        dispositions.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-same-scope",
        )

    with database.transaction() as connection:
        verdict = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)

    assert verdict.result == "same_scope"
    assert verdict.disposition is not None
    assert verdict.disposition.disposition == "same_scope"
    # A ``same_scope`` verdict is never a ``scope_required`` hold, so it
    # never appends this event.
    assert _event_count(database, SCOPE_REQUIRED_EVENT) == 0


@pytest.mark.parametrize("kind", ["new_scope", "obsolete"])
def test_check_in_done_after_new_scope_or_obsolete_despite_blocking_residual(
    database: Database, collaborators: dict[str, Any], kind: str
) -> None:
    _seed_admitted_issue(database)
    _seed_claim(database)
    barrier: CompletionBarrier = collaborators["barrier"]
    dispositions: ResidualDispositionStore = collaborators["dispositions"]

    if kind == "new_scope":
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
            node_id="roadmap:follow-up-check-in",
        )
    else:
        decision = ResidualDecision(
            kind="obsolete", decided_by="operator-1", evidence={"predicate": "x"}
        )
        follow_up = None

    with database.transaction() as connection:
        dispositions.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key=f"k-{kind}",
            follow_up=follow_up,
            reason="stale" if kind == "obsolete" else None,
        )

    with database.transaction() as connection:
        verdict = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)

    assert verdict.result == "done"
    assert verdict.disposition is not None
    assert verdict.disposition.disposition == kind


def test_check_in_ignores_shared_session_child_without_same_issue_packet(
    database: Database, collaborators: dict[str, Any]
) -> None:
    """INFRA-322 (repair item 3; binding rule updated per Sol 508046b3,
    packet C02, and again per Sol 8e5d1413): a started ``lead_children``
    row on the issue's own live assignment session is NOT a residual of
    this issue just because the session matches -- ``lead_children`` has
    no issue/packet column, so the shared lead session's one live child
    used to be attributed to every issue assigned to it (an issue's
    ``lead_assignments`` row is never superseded except by a fresh
    dispatch to the SAME issue/cell, so a merged issue's assignment
    residual is real and pre-existing, unrelated to this fix -- an
    ``obsolete`` disposition covers exactly that, mirroring
    ``test_check_in_done_after_new_scope_or_obsolete_despite_blocking_residual``).
    With no same-issue nonterminal packet in the shared session,
    ``check_in`` reaches ``done``: the unrelated started child never
    appeared in the inventory the disposition had to cover. Once a
    same-issue reserved packet appears in that SAME session AND is
    bound to that exact started child through an EVIDENCED
    ``lead_child_invocations`` row (Sol 8e5d1413: ``child_id`` and
    ``tool_use_id`` are different namespaces, never compared directly --
    session membership or issue-level "some nonterminal packet exists"
    is no longer sufficient, per C02's per-child attribution rule), the
    child is exact-ownership-tied to this issue -- a brand-new,
    uncovered residual -- and ``check_in`` holds again, with both the
    packet and the child now blocking."""

    _seed_admitted_issue(database)
    barrier: CompletionBarrier = collaborators["barrier"]
    dispositions: ResidualDispositionStore = collaborators["dispositions"]

    session_id = "session-shared"
    database.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, created_at, updated_at"
        ") VALUES ('assignment-shared', 1, ?, ?, ?, ?, 'max-a', "
        "'instruction-1', 'transition-1', 'acknowledged', ?, ?)",
        (PROJECT, ISSUE, CELL, session_id, STAMP, STAMP),
    )
    database.execute(
        "INSERT INTO lead_children(session_id, child_id, state, started_at) "
        "VALUES (?, 'child-unrelated', 'started', ?)",
        (session_id, STAMP),
    )

    # The assignment is this issue's only genuine residual -- the
    # unrelated child on the shared session is not attributed to this
    # issue at all, so it is not part of the inventory the disposition
    # covers.
    decision = ResidualDecision(
        kind="obsolete", decided_by="operator-1", evidence={"predicate": "verified"}
    )
    with database.transaction() as connection:
        dispositions.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-obsolete-covers-assignment",
            reason="stale",
        )

    with database.transaction() as connection:
        verdict = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)

    assert verdict.result == "done"
    assert [r for r in verdict.inventory.residuals if r.kind == "child"] == []

    # A same-issue reserved packet now lands in the SAME session --
    # exact issue/packet ownership ties the started child to this issue
    # for the first time, so it (and the packet) is a brand-new,
    # uncovered residual.
    database.execute(
        "INSERT INTO subagent_packets("
        "packet_id, issue_id, project_key, cell_id, session_id, generation, "
        "model_tier, effort, allowed_files_json, worktree, depends_on_json, "
        "red_test, verification_json, invariants, resource_note, state, "
        "tool_use_id, created_at, updated_at"
        ") VALUES ('packet-shared', ?, ?, ?, ?, 1, 'sonnet', 'medium', '[]', "
        "'/tmp/wt', '[]', 'pytest -q', '[]', 'none', 'low', 'reserved', "
        "'toolu_shared', ?, ?)",
        (ISSUE, PROJECT, CELL, session_id, STAMP, STAMP),
    )
    # The evidenced binding (Sol 8e5d1413) -- never a raw
    # ``child_id`` == ``tool_use_id`` equality -- that ties the started
    # child to this exact packet's invocation.
    database.execute(
        "INSERT INTO lead_child_invocations("
        "session_id, child_id, tool_use_id, source, bound_at"
        ") VALUES (?, 'child-unrelated', 'toolu_shared', 'launch_result', ?)",
        (session_id, STAMP),
    )

    with database.transaction() as connection:
        second_verdict = barrier.check_in(
            connection, project_key=PROJECT, issue_id=ISSUE
        )

    assert second_verdict.result == "scope_required"
    assert second_verdict.reason == UNCOVERED_RESIDUALS
    blocking_kinds = {r.kind for r in second_verdict.inventory.blocking}
    assert "child" in blocking_kinds
    assert "packet" in blocking_kinds


# =====================================================================
# CompletionBarrier.dispose_in
# =====================================================================


def test_dispose_in_refuses_new_scope_without_follow_up_issue_id(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database)
    _seed_claim(database)
    barrier: CompletionBarrier = collaborators["barrier"]

    decision = ResidualDecision(kind="new_scope", decided_by="operator-1", evidence={})
    with (
        pytest.raises(CompletionRefused) as excinfo,
        database.transaction() as connection,
    ):
        barrier.dispose_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-refuse-1",
        )
    assert excinfo.value.reason == FOLLOW_UP_REQUIRED
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0


def test_dispose_in_refuses_obsolete_without_evidence(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database)
    _seed_claim(database)
    barrier: CompletionBarrier = collaborators["barrier"]

    decision = ResidualDecision(kind="obsolete", decided_by="operator-1", evidence={})
    with (
        pytest.raises(CompletionRefused) as excinfo,
        database.transaction() as connection,
    ):
        barrier.dispose_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-refuse-2",
        )
    assert excinfo.value.reason == EVIDENCE_REQUIRED
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0


def test_dispose_in_refuses_empty_decider(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database)
    _seed_claim(database)
    barrier: CompletionBarrier = collaborators["barrier"]

    decision = ResidualDecision(kind="obsolete", decided_by="   ", evidence={"a": "1"})
    with (
        pytest.raises(CompletionRefused) as excinfo,
        database.transaction() as connection,
    ):
        barrier.dispose_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-refuse-3",
        )
    assert excinfo.value.reason == DECIDER_REQUIRED
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0


def test_dispose_in_refuses_without_any_decision_residuals_undispositioned(
    database: Database, collaborators: dict[str, Any]
) -> None:
    """``dispose_in`` always receives a decision from its caller (the
    CLI), but the resolver refuses just as it would for ``check_in``'s
    own ``None`` case when the decision itself is malformed for its
    kind -- covered above. This test instead proves ``dispose_in`` is a
    true no-op on refusal: not even a partial write survives."""

    _seed_admitted_issue(database)
    _seed_claim(database)
    barrier: CompletionBarrier = collaborators["barrier"]

    decision = ResidualDecision(kind="new_scope", decided_by="operator-1", evidence={})
    with pytest.raises(CompletionRefused), database.transaction() as connection:
        barrier.dispose_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-refuse-4",
        )
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0
    assert _event_count(database, "residual_disposition.applied") == 0


# =====================================================================
# Acceptance 3: new_scope orders the follow-up strictly before Done
# =====================================================================


class _FailingWorkGraph:
    """A work-graph double whose link step always fails, to prove
    ``ResidualDispositionStore.apply_in``'s own atomicity from the
    barrier's side of the seam."""

    def link_follow_up_in(self, connection: Any, **kwargs: Any) -> None:
        raise RuntimeError("link failed")


def test_dispose_new_scope_link_failure_leaves_the_parent_not_done(
    database: Database,
) -> None:
    _seed_admitted_issue(database, state=IssueState.POST_MERGE_ACCEPTANCE.value)
    _seed_claim(database)
    events = EventStore(database)
    queue = QueueService(database, events, registered_projects={PROJECT})
    dispositions = ResidualDispositionStore(
        database, events=events, queue=queue, work_graph=_FailingWorkGraph()
    )
    barrier = CompletionBarrier(database, events=events, dispositions=dispositions)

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
        node_id="roadmap:follow-up-fail",
    )

    with pytest.raises(RuntimeError), database.transaction() as connection:
        barrier.dispose_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-link-fail",
            follow_up=follow_up,
        )

    # Nothing from the failed write survives -- not the disposition,
    # not the follow-up admission (the SAME transaction as the link).
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0
    assert (
        database.scalar(
            "SELECT count(*) FROM admitted_issues WHERE issue_id = ?",
            (FOLLOW_UP_ISSUE,),
        )
        == 0
    )
    parent_row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ).fetchone()
    assert str(parent_row["state"]) == IssueState.POST_MERGE_ACCEPTANCE.value

    # And because nothing was ever applied, the parent still cannot
    # complete -- proving the two steps really are ordered, never
    # accidentally both-or-neither in the caller's favor.
    queue.residual_check = lambda connection, project_key, issue_id: barrier.check_in(
        connection, project_key=project_key, issue_id=issue_id
    )
    with pytest.raises(ScopeRequired):
        queue.complete(ISSUE, reason="x", evidence="y")


def test_dispose_new_scope_then_queue_complete_succeeds_in_that_order(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database, state=IssueState.POST_MERGE_ACCEPTANCE.value)
    _seed_claim(database)
    queue: QueueService = collaborators["queue"]
    barrier: CompletionBarrier = collaborators["barrier"]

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
        node_id="roadmap:follow-up-ok",
    )
    with database.transaction() as connection:
        outcome = barrier.dispose_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-new-scope-ok",
            follow_up=follow_up,
        )
    assert outcome.record.disposition == "new_scope"

    # The disposition (and its follow-up) is durable, but the parent's
    # own Done transition is a strictly LATER, separate step.
    parent_row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ).fetchone()
    assert str(parent_row["state"]) == IssueState.POST_MERGE_ACCEPTANCE.value

    queue.residual_check = lambda connection, project_key, issue_id: barrier.check_in(
        connection, project_key=project_key, issue_id=issue_id
    )
    issue = queue.complete(ISSUE, reason="follow-up split off", evidence="disposition")
    assert issue.state is IssueState.DONE


def test_dispose_obsolete_then_queue_complete_succeeds(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database)
    _seed_claim(database)
    queue: QueueService = collaborators["queue"]
    barrier: CompletionBarrier = collaborators["barrier"]

    decision = ResidualDecision(
        kind="obsolete", decided_by="operator-1", evidence={"predicate": "verified"}
    )
    with database.transaction() as connection:
        outcome = barrier.dispose_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-obsolete-ok",
            reason="stale review row",
        )
    assert outcome.record.disposition == "obsolete"

    queue.residual_check = lambda connection, project_key, issue_id: barrier.check_in(
        connection, project_key=project_key, issue_id=issue_id
    )
    issue = queue.complete(ISSUE, reason="resolved via disposition", evidence="ops")
    assert issue.state is IssueState.DONE


# =====================================================================
# QueueService.complete refusal (acceptance 5)
# =====================================================================


def test_queue_complete_refuses_scope_required(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database)
    _seed_claim(database)
    queue: QueueService = collaborators["queue"]
    barrier: CompletionBarrier = collaborators["barrier"]
    queue.residual_check = lambda connection, project_key, issue_id: barrier.check_in(
        connection, project_key=project_key, issue_id=issue_id
    )

    with pytest.raises(ScopeRequired) as excinfo:
        queue.complete(ISSUE, reason="operator says done", evidence="linear")
    assert excinfo.value.result == "scope_required"
    assert len(excinfo.value.residuals) == 1
    assert excinfo.value.residuals[0].kind == "claim"

    issue_row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ).fetchone()
    assert str(issue_row["state"]) == IssueState.IN_DEVELOPMENT.value


def test_queue_complete_refuses_after_same_scope_disposition(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database, state=IssueState.POST_MERGE_ACCEPTANCE.value)
    _seed_claim(database)
    _seed_project_cell(database)
    queue: QueueService = collaborators["queue"]
    barrier: CompletionBarrier = collaborators["barrier"]
    dispositions: ResidualDispositionStore = collaborators["dispositions"]

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with database.transaction() as connection:
        dispositions.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-same-scope-refuse",
        )

    queue.residual_check = lambda connection, project_key, issue_id: barrier.check_in(
        connection, project_key=project_key, issue_id=issue_id
    )
    with pytest.raises(ScopeRequired) as excinfo:
        queue.complete(ISSUE, reason="operator says done", evidence="linear")
    assert excinfo.value.result == "same_scope"


def test_queue_complete_unaffected_when_no_residual_check_wired(
    database: Database, collaborators: dict[str, Any]
) -> None:
    """``residual_check`` defaults to ``None`` -- ``complete`` behaves
    byte-for-byte as before the barrier existed (acceptance 1)."""

    _seed_admitted_issue(database)
    _seed_claim(database)
    queue: QueueService = collaborators["queue"]
    assert queue.residual_check is None

    issue = queue.complete(ISSUE, reason="operator says done", evidence="linear")
    assert issue.state is IssueState.DONE


# =====================================================================
# ReviewService._project_after_merge wiring, end to end
# (tests.integration.test_codex_merge_acceptance.Acceptance)
# =====================================================================


@pytest.fixture
def acceptance(tmp_path: Path) -> Iterator[Acceptance]:
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def _wire_completion_barrier(acceptance: Acceptance) -> CompletionBarrier:
    work_graph = WorkGraphStore(acceptance.database, events=acceptance.events)
    dispositions = ResidualDispositionStore(
        acceptance.database,
        events=acceptance.events,
        queue=acceptance.queue,
        work_graph=work_graph,
        assignments=acceptance.assignments,
    )
    barrier = CompletionBarrier(
        acceptance.database, events=acceptance.events, dispositions=dispositions
    )
    acceptance.service.completion_barrier = barrier
    return barrier


def _admit(acceptance: Acceptance, issue_id: str) -> None:
    acceptance.queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key="demo",
            linear_priority=1,
            admitted_by="operator",
            instruction_id=f"chat-{issue_id}",
        )
    )


def _seed_packet(
    database: Database,
    *,
    issue_id: str = "ENG-9",
    project_key: str = "demo",
    packet_id: str = "packet-1",
    cell_id: str = "cell-demo",
    session_id: str = "session-packet-1",
    state: str = "reserved",
) -> None:
    """INFRA-322: a genuine same-issue delegation packet -- the shape
    the terminal ownership finalizer itself holds on (writing nothing)
    rather than the issue's own routine assignment/claim, which it now
    retires mechanically before the barrier is ever consulted."""

    database.execute(
        "INSERT INTO subagent_packets("
        "packet_id, issue_id, project_key, cell_id, session_id, generation, "
        "model_tier, effort, allowed_files_json, worktree, depends_on_json, "
        "red_test, verification_json, invariants, resource_note, state, "
        "created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, 1, 'sonnet', 'medium', '[]', '/tmp/wt', "
        "'[]', 'pytest -q', '[]', 'none', 'low', ?, ?, ?)",
        (packet_id, issue_id, project_key, cell_id, session_id, state, STAMP, STAMP),
    )


def _seed_own_assignment(
    database: Database,
    *,
    issue_id: str = "ENG-9",
    project_key: str = "demo",
    assignment_id: str = "assignment-eng-9",
    cell_id: str = "cell-demo",
    session_id: str = "session-eng-9",
    state: str = "acknowledged",
    work_claim_id: str | None = None,
) -> None:
    """A live (``published``/``acknowledged``) assignment owned by the
    issue itself -- the routine shape INFRA-322's terminal ownership
    finalizer retires mechanically, never a genuine blocking residual.

    ``work_claim_id``, when given, is the exact same-epoch retiring
    linkage (INFRA-349 correction 819f87ec, packet 3): the durable
    ``lead_assignments.work_claim_id`` naming the active development
    claim this SAME assignment owns, created (``STAMP``, well before
    ``NOW``/``settled_at``) as part of the SAME dispatch that opened the
    claim -- the production shape ``settle_issue_ownership_in`` proves
    identity through (``referenced_claim_ids``/``retired_claim_ids`` in
    ``terminal_ownership.py``) rather than the bare-cell-id legacy
    inference ``_associate_legacy_claim`` falls back to when no
    assignment names the claim at all.
    """

    database.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, work_claim_id, created_at, updated_at"
        ") VALUES (?, 1, ?, ?, ?, ?, 'max-a', 'instruction-1', "
        "'transition-1', ?, ?, ?, ?)",
        (
            assignment_id,
            project_key,
            issue_id,
            cell_id,
            session_id,
            state,
            work_claim_id,
            STAMP,
            STAMP,
        ),
    )


@pytest.mark.asyncio
async def test_acceptance_1_no_barrier_wired_reaches_done_unchanged(
    acceptance: Acceptance,
) -> None:
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE


@pytest.mark.asyncio
async def test_acceptance_1_barrier_wired_with_no_residuals_reaches_done(
    acceptance: Acceptance,
) -> None:
    _wire_completion_barrier(acceptance)
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE


@pytest.mark.asyncio
async def test_acceptance_5_after_merge_holds_on_blocking_residual(
    acceptance: Acceptance,
) -> None:
    """INFRA-322: the blocking residual is a genuine same-issue packet
    (not the issue's own claim, which the terminal ownership finalizer
    now retires before the barrier is ever weighed)."""

    _admit(acceptance, "ENG-9")
    _seed_packet(acceptance.database, state="reserved")
    _wire_completion_barrier(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    # ``record_verdict``/``complete_review`` already moved the issue to
    # REVIEW before the merge attempt; the hold (finalizer or barrier)
    # on the DONE CAS leaves it there -- never DONE, never QA.
    assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW
    assert _completion_held_count(acceptance.database) == 1


@pytest.mark.asyncio
async def test_acceptance_6_after_merge_check_is_idempotent_across_replays(
    acceptance: Acceptance,
) -> None:
    """INFRA-322: idempotency across replays now covers the terminal
    ownership finalizer's own hold, not only the barrier's -- a reserved
    same-issue packet is a genuine residual the finalizer holds on."""

    _admit(acceptance, "ENG-9")
    _seed_packet(acceptance.database, state="reserved")
    _wire_completion_barrier(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert _completion_held_count(acceptance.database) == 1
    state_after_merge = acceptance.queue.get("ENG-9").state

    record = acceptance.service._get("review:demo:evt-1")
    await acceptance.service._project_after_merge(record, reconciling=True)
    await acceptance.service._project_after_merge(record, reconciling=True)

    assert _completion_held_count(acceptance.database) == 1
    assert acceptance.queue.get("ENG-9").state is state_after_merge
    # Zero writes on every held replay -- no ownership row was ever
    # touched while the genuine packet residual still stands.
    assert _event_count(acceptance.database, "ownership.terminal_settled") == 0


@pytest.mark.asyncio
async def test_acceptance_2_after_merge_same_scope_holds_in_development(
    acceptance: Acceptance,
) -> None:
    """INFRA-322: the blocking residual is a genuine same-issue packet;
    the issue's own claim/assignment are no longer what this disposition
    has to cover."""

    _admit(acceptance, "ENG-9")
    _seed_packet(acceptance.database, state="reserved")
    acceptance.seat_cell(cell_id="cell-demo")
    barrier = _wire_completion_barrier(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert _completion_held_count(acceptance.database) == 1

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with acceptance.database.transaction() as connection:
        dispose_outcome = barrier.dispose_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            decision=decision,
            idempotency_key="k-same-scope-after-merge",
            brief="please finish the residual review comments",
        )
    assert dispose_outcome.assignment is not None
    # Exactly like ``ReviewService._dispatch_acceptance_assignment``: the
    # durable row is the truth; this only routes it to the channel.
    acceptance.assignments.notify_committed(dispose_outcome.assignment)
    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    assert acceptance.database.scalar("SELECT count(*) FROM lead_assignments") == 1

    # A REPLAY of the after-merge projection (e.g. reconciliation
    # re-deriving an already-``merged`` review) must never transition
    # the issue, nor publish a second wake.
    record = acceptance.service._get("review:demo:evt-1")
    await acceptance.service._project_after_merge(record, reconciling=True)
    await acceptance.service._project_after_merge(record, reconciling=True)

    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    assert acceptance.database.scalar("SELECT count(*) FROM lead_assignments") == 1
    # No fresh hold either -- the disposition already resolves the
    # blocking residual for every replay (INFRA-322: whichever of the
    # finalizer or the barrier would otherwise re-raise it).
    assert _completion_held_count(acceptance.database) == 1


# =====================================================================
# Reviewer correction, packet 1: every Done path guarded; a hold
# survives replay of ``reconcile_post_merge_projections``.
# =====================================================================


@pytest.mark.asyncio
async def test_reconcile_post_merge_projections_holds_repeatedly_on_a_blocking_residual(
    acceptance: Acceptance,
) -> None:
    """INFRA-322: the residual is a genuine same-issue packet -- the
    issue's own claim is routine ownership and is never the reason this
    holds."""

    _admit(acceptance, "ENG-9")
    _seed_packet(acceptance.database, state="reserved")
    _wire_completion_barrier(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW

    for _ in range(3):
        await acceptance.service.reconcile_post_merge_projections("demo")
        assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW
        assert (
            acceptance.database.scalar("SELECT count(*) FROM residual_dispositions")
            == 0
        )
        assert [t for t in acceptance.linear.targets if t[1] == "Done"] == []
    # The packet itself is still the durably-reserved row it always was --
    # nothing here ever closed or superseded it, and zero ownership rows
    # were ever touched while the genuine residual still stands.
    packet_row = acceptance.database.execute(
        "SELECT state FROM subagent_packets WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert str(packet_row["state"]) == "reserved"
    assert _event_count(acceptance.database, "ownership.terminal_settled") == 0


@pytest.mark.asyncio
async def test_reconcile_post_merge_never_reconstructs_done_with_no_effect_row(
    acceptance: Acceptance,
) -> None:
    """Defense in depth: even with NO after-merge effect row of any kind
    (a pre-fix durable state, or any future path that reaches this
    recovery without ever running ``_completion_pre_check``), the
    missing-intent recovery re-checks the completion barrier itself
    before ever reconstructing a Done intent. INFRA-322: the residual is
    a genuine same-issue packet, not the issue's own claim."""

    _admit(acceptance, "ENG-9")
    _seed_packet(acceptance.database, state="reserved")
    _wire_completion_barrier(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW

    acceptance.database.execute("DELETE FROM external_effects")

    await acceptance.service.reconcile_post_merge_projections("demo")

    assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW
    assert (
        acceptance.database.scalar("SELECT count(*) FROM residual_dispositions") == 0
    )
    assert [t for t in acceptance.linear.targets if t[1] == "Done"] == []


@pytest.mark.asyncio
async def test_reconcile_acceptance_holds_satisfied_gate_then_recovers(
    acceptance: Acceptance,
) -> None:
    """Acceptance-satisfied completion (``reconcile_acceptance``'s own
    Done path) is gated by the SAME barrier, and its recovery boundary
    completes the issue only once the residual is resolved. INFRA-322:
    the blocking residual is a genuine same-issue packet -- the issue's
    own claim and its own live acceptance assignment are routine
    ownership the terminal ownership finalizer retires mechanically, in
    the same pass that finally reaches Done."""

    _admit(acceptance, "ENG-9")
    _seed_claim(acceptance.database, issue_id="ENG-9", cell_id="cell-demo")
    _seed_packet(acceptance.database, state="reserved")
    acceptance.seat_cell(cell_id="cell-demo")
    _wire_completion_barrier(acceptance)
    acceptance.gates.require(
        "ENG-9", instruction_id="chat-9", predicates=("operator_signoff",)
    )

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.POST_MERGE_ACCEPTANCE

    acceptance.gates.satisfy("ENG-9", evidence={"operator_signoff": "yes"})

    repairs = await acceptance.service.reconcile_acceptance("demo")
    assert [repair.action for repair in repairs] == ["held"]
    assert acceptance.queue.get("ENG-9").state is IssueState.POST_MERGE_ACCEPTANCE
    assert [t for t in acceptance.linear.targets if t[1] == "Done"] == []

    # Replaying the recovery pass while still blocked changes nothing
    # further -- it is a stable hold, not a retry storm.
    repairs_again = await acceptance.service.reconcile_acceptance("demo")
    assert [repair.action for repair in repairs_again] == ["held"]
    assert acceptance.queue.get("ENG-9").state is IssueState.POST_MERGE_ACCEPTANCE
    # The claim, and the live acceptance assignment the gate's own hold
    # dispatched, are both still untouched -- the finalizer never writes
    # anything while the genuine packet residual stands.
    claim_row = acceptance.database.execute(
        "SELECT state FROM work_claims WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert str(claim_row["state"]) == "active"

    acceptance.database.execute(
        "UPDATE subagent_packets SET state = 'accepted' WHERE issue_id = 'ENG-9'"
    )

    repairs_resolved = await acceptance.service.reconcile_acceptance("demo")
    assert [repair.action for repair in repairs_resolved] == ["completed"]
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE
    assert ("ENG-9", "Done", "operator") in acceptance.linear.targets

    # INFRA-322: the issue's own claim and its own live acceptance
    # assignment are retired mechanically now that Done is reached.
    claim_row_after = acceptance.database.execute(
        "SELECT state FROM work_claims WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert str(claim_row_after["state"]) == "closed"
    assignment_row = acceptance.database.execute(
        "SELECT state FROM lead_assignments WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert str(assignment_row["state"]) == "superseded"


# =====================================================================
# SECOND reviewer correction, packet 1: a genuine pending Done effect
# is re-validated against the current barrier/disposition before ever
# being replayed, and a durable ``completion_held`` hold converges
# (or is superseded) instead of excluding the issue forever.
# =====================================================================


@pytest.mark.asyncio
async def test_reconcile_never_replays_a_stale_pending_done_effect_after_same_scope(
    acceptance: Acceptance,
) -> None:
    """P1(a): a first Done-projection failure leaves a genuine pending
    after-merge effect (the queue's own Done CAS already committed --
    there were no residuals at merge time -- only the Linear write
    failed). A ``same_scope`` disposition applied afterward, once new
    residual work resumes, must never have that stale Done replayed
    over it by ``reconcile_post_merge_projections``."""

    _admit(acceptance, "ENG-9")
    acceptance.seat_cell(cell_id="cell-demo")
    barrier = _wire_completion_barrier(acceptance)

    real_project = acceptance.linear.project
    state = {"raised": False}

    async def _flaky_project(issue_id: str, target: Any, effect_id: str) -> object:
        if not state["raised"] and target.status == "Done":
            state["raised"] = True
            raise RuntimeError("simulated linear outage")
        return await real_project(issue_id, target, effect_id=effect_id)

    acceptance.linear.project = _flaky_project  # type: ignore[method-assign]

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    # No residuals existed at merge time -- the barrier said "done" and
    # the queue's own Done CAS committed even though the Linear write
    # that followed failed and was swallowed by ``_project_fail_soft``.
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE
    assert [t for t in acceptance.linear.targets if t[1] == "Done"] == []
    pending_row = acceptance.database.execute(
        "SELECT state FROM external_effects WHERE effect_id LIKE "
        "'linear:%:after-merge:%'"
    ).fetchone()
    assert str(pending_row["state"]) == "pending"

    # New residual work resumes on the (already-Done) issue.
    _seed_claim(acceptance.database, issue_id="ENG-9", cell_id="cell-demo")

    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with acceptance.database.transaction() as connection:
        dispose_outcome = barrier.dispose_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            decision=decision,
            idempotency_key="k-same-scope-reopen-done",
            brief="please finish the follow-on work",
        )
    assert dispose_outcome.assignment is not None
    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT

    acceptance.linear.project = real_project  # type: ignore[method-assign]

    for _ in range(3):
        await acceptance.service.reconcile_post_merge_projections("demo")
        assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
        assert [t for t in acceptance.linear.targets if t[1] == "Done"] == []

    effect_row = acceptance.database.execute(
        "SELECT state, response_json FROM external_effects WHERE effect_id "
        "LIKE 'linear:%:after-merge:%'"
    ).fetchone()
    assert str(effect_row["state"]) == "completed"
    response = json.loads(str(effect_row["response_json"]))
    assert response["superseded"] is True
    assert response["reason"] == "superseded_by_same_scope"


@pytest.mark.asyncio
async def test_reconcile_converges_a_held_completion_once_the_residual_closes(
    acceptance: Acceptance,
) -> None:
    """P1(b): a merge held by an active residual stays held across
    repeated recovery with no Done projection; closing the residual
    lets the NEXT recovery pass converge it to Done with exactly one
    successful projection, and every further pass is a stable no-op.
    INFRA-322: the residual is a genuine same-issue packet -- the
    issue's own claim is routine ownership, retired mechanically by the
    terminal ownership finalizer in the SAME pass that reaches Done.

    INFRA-349 correction 819f87ec (packet 3): the issue's own claim is
    given its production-shaped identity -- the SAME-epoch retiring
    ``lead_assignments`` row that names it by ``work_claim_id``, created
    (``STAMP``) well before the merge settles (``NOW``) -- rather than
    left as a bare claim with no assignment at all. Without that
    linkage (and with no assignment for this issue in ANY state),
    ``settle_issue_ownership_in``'s identity association
    (``_associate_legacy_claim``) correctly refuses to guess which
    epoch the claim belongs to and holds the WHOLE settlement closed
    (``legacy_claim_unassociated``) -- so the claim would never close
    and the issue would never reach Done, which is exactly the
    fail-closed contract ``test_terminal_ownership_flow.py``'s
    unassociated-claim cases prove separately."""

    _admit(acceptance, "ENG-9")
    _seed_claim(
        acceptance.database, issue_id="ENG-9", claim_id="claim-1", cell_id="cell-demo"
    )
    _seed_own_assignment(acceptance.database, work_claim_id="claim-1")
    _seed_packet(acceptance.database, state="reserved")
    _wire_completion_barrier(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW

    for _ in range(3):
        await acceptance.service.reconcile_post_merge_projections("demo")
        assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW
        assert [t for t in acceptance.linear.targets if t[1] == "Done"] == []

    hold_row = acceptance.database.execute(
        "SELECT state FROM external_effects WHERE adapter = 'completion_barrier' "
        "AND operation = 'completion_held'"
    ).fetchone()
    assert str(hold_row["state"]) == "completed"
    # The issue's own claim is untouched while the genuine residual holds.
    claim_row = acceptance.database.execute(
        "SELECT state FROM work_claims WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert str(claim_row["state"]) == "active"

    acceptance.database.execute(
        "UPDATE subagent_packets SET state = 'accepted' WHERE issue_id = 'ENG-9'"
    )

    await acceptance.service.reconcile_post_merge_projections("demo")
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE
    done_targets = [t for t in acceptance.linear.targets if t[1] == "Done"]
    assert done_targets == [("ENG-9", "Done", "operator")]

    hold_row_after = acceptance.database.execute(
        "SELECT state FROM external_effects WHERE adapter = 'completion_barrier' "
        "AND operation = 'completion_held'"
    ).fetchone()
    assert str(hold_row_after["state"]) == "applied"
    # INFRA-322: the issue's own claim is closed mechanically, in the
    # same pass, by the terminal ownership finalizer.
    claim_row_after = acceptance.database.execute(
        "SELECT state FROM work_claims WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert str(claim_row_after["state"]) == "closed"
    assert _event_count(acceptance.database, "ownership.terminal_settled") == 1

    for _ in range(2):
        await acceptance.service.reconcile_post_merge_projections("demo")
        assert acceptance.queue.get("ENG-9").state is IssueState.DONE
        assert [t for t in acceptance.linear.targets if t[1] == "Done"] == [
            ("ENG-9", "Done", "operator")
        ]


@pytest.mark.asyncio
async def test_reconcile_holds_forever_on_a_genuinely_unassociated_claim(
    acceptance: Acceptance,
) -> None:
    """INFRA-349 correction 819f87ec (packet 3), end to end, close_claims
    =True path: a bare active development claim that NO ``lead_
    assignments`` row for the issue names -- in ANY state, ever -- can
    never be identity-associated to a settling epoch (``_associate_
    legacy_claim`` returns ``"absent"``: no retiring or continuation
    candidate shares its ``cell_id`` because none exists at all).
    ``settle_issue_ownership_in`` must fail the WHOLE settlement CLOSED
    (``legacy_claim_unassociated``) with zero writes, through the SAME
    ``_settle_ownership_before_done_in`` (``close_claims=True``) choke
    point every ordinary merge runs before its Done CAS -- so the issue
    is held in Review FOREVER (never Done), the claim is never closed,
    no ``ownership.terminal_settled`` event is ever journaled, and
    every repeated recovery pass is a stable, zero-write no-op. The
    durable ``completion_held`` marker this hold records is written
    ONCE and then never changes (unlike the fixed-and-since-resolved
    packet-residual hold in ``test_reconcile_converges_a_held_
    completion_once_the_residual_closes`` above, whose marker flips
    from ``completed`` to ``applied`` once the residual clears) --
    this is the negative twin of that test, proving the fail-closed
    contract still holds when NO production-shaped linkage exists at
    all, not only that a genuinely production-shaped one converges."""

    _admit(acceptance, "ENG-9")
    _seed_claim(acceptance.database, issue_id="ENG-9", claim_id="claim-1")
    _wire_completion_barrier(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW

    for _ in range(3):
        await acceptance.service.reconcile_post_merge_projections("demo")
        assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW
        assert [t for t in acceptance.linear.targets if t[1] == "Done"] == []

    # The finalizer's own hold (never the barrier's ``scope_required``,
    # since the barrier is never even consulted) is durably recorded
    # and never changes state across every replay -- the claim is
    # untouched and no terminal settlement is ever journaled.
    hold_row = acceptance.database.execute(
        "SELECT state, request_json FROM external_effects "
        "WHERE adapter = 'completion_barrier' AND operation = 'completion_held'"
    ).fetchone()
    assert str(hold_row["state"]) == "completed"
    hold_request = json.loads(str(hold_row["request_json"]))
    assert hold_request["reason"] == "ownership_held:legacy_claim_unassociated:claim-1"
    claim_row = acceptance.database.execute(
        "SELECT state FROM work_claims WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert str(claim_row["state"]) == "active"
    assert _event_count(acceptance.database, "ownership.terminal_settled") == 0
    assert acceptance.database.scalar("SELECT count(*) FROM lead_assignments") == 0


# =====================================================================
# Reviewer correction, packet 2: coverage binding -- an obsolete/
# new_scope disposition never silently authorizes a DIFFERENT
# (later-arriving) residual's completion.
# =====================================================================


def test_check_in_holds_for_a_new_residual_after_obsolete_covered_only_the_old_one(
    database: Database, collaborators: dict[str, Any]
) -> None:
    _seed_admitted_issue(database)
    _seed_claim(database, claim_id="claim-1")
    barrier: CompletionBarrier = collaborators["barrier"]
    dispositions: ResidualDispositionStore = collaborators["dispositions"]

    decision = ResidualDecision(
        kind="obsolete", decided_by="operator-1", evidence={"predicate": "verified"}
    )
    with database.transaction() as connection:
        dispositions.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-obsolete-covers-r1",
            reason="stale",
        )

    # R1 resolves exactly as the disposition described.
    database.execute(
        "UPDATE work_claims SET state = 'closed' WHERE claim_id = 'claim-1'"
    )
    # A brand-new, unrelated blocking claim (R2) appears afterward.
    _seed_claim(database, claim_id="claim-2", cell_id="cell-2")

    with database.transaction() as connection:
        verdict = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)

    assert verdict.result == "scope_required"
    assert verdict.reason == UNCOVERED_RESIDUALS
    assert [r.identity for r in verdict.inventory.blocking] == ["claim-2"]


# =====================================================================
# SECOND reviewer correction, packet 2: a revision fingerprint --
# identity alone cannot prove a covered residual's content is
# unchanged.
# =====================================================================


def _bind_to_verification_gate(database: Database, node_id: str) -> None:
    """INFRA-454: a lone unbound node carrying the issue id is the issue's
    OWN node, which its Done write completes, so it is never a residual.
    Binding the node to a verification gate makes it genuinely
    outstanding work of the issue, the residual these tests cover."""

    # Production-shaped: through ``bind_node_in``'s own validation, so the
    # executor is ``verification:<gate_id>`` and the policy carries all
    # eight keys a real verification binding must.
    with database.transaction() as connection:
        bind_node_in(
            connection,
            node_id=node_id,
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
            now=datetime.fromisoformat(STAMP),
        )


def test_check_in_holds_when_a_covered_work_node_is_rescoped_under_obsolete(
    database: Database, collaborators: dict[str, Any]
) -> None:
    """P2(a): re-scoping the SAME roadmap node id with new required
    content and a new (still nonterminal) state, after an ``obsolete``
    disposition covered its earlier content, must hold completion again
    until a fresh disposition -- identity alone is not proof of
    unchanged scope."""

    _seed_admitted_issue(database)
    work_graph: WorkGraphStore = collaborators["work_graph"]
    barrier: CompletionBarrier = collaborators["barrier"]
    dispositions: ResidualDispositionStore = collaborators["dispositions"]

    work_graph.upsert_node(
        node_id="roadmap:node-1",
        project_key=PROJECT,
        title="ship the thing",
        issue_id=ISSUE,
        deliverable="an obsolete deliverable",
        state="planned",
    )
    _bind_to_verification_gate(database, "roadmap:node-1")

    decision = ResidualDecision(
        kind="obsolete", decided_by="operator-1", evidence={"predicate": "verified"}
    )
    with database.transaction() as connection:
        dispositions.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-obsolete-covers-node",
            reason="stale deliverable",
        )

    with database.transaction() as connection:
        verdict = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)
    assert verdict.result == "done"

    # The SAME node id is re-scoped with new required content and moved
    # out of ``planned`` -- the disposition's frozen coverage never
    # named this content.
    work_graph.upsert_node(
        node_id="roadmap:node-1",
        project_key=PROJECT,
        title="ship a DIFFERENT thing",
        issue_id=ISSUE,
        deliverable="a fresh required deliverable",
        state="running",
    )

    with database.transaction() as connection:
        verdict = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)
    assert verdict.result == "scope_required"
    assert verdict.reason == UNCOVERED_RESIDUALS
    assert [r.identity for r in verdict.inventory.blocking] == ["roadmap:node-1"]

    # A fresh disposition against the CURRENT content resolves it again.
    with database.transaction() as connection:
        dispositions.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-obsolete-covers-node-again",
            reason="re-verified",
        )
    with database.transaction() as connection:
        verdict = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)
    assert verdict.result == "done"


def test_check_in_holds_when_a_covered_work_node_is_rescoped_under_new_scope(
    database: Database, collaborators: dict[str, Any]
) -> None:
    """P2(a), repeated for ``new_scope``."""

    _seed_admitted_issue(database)
    work_graph: WorkGraphStore = collaborators["work_graph"]
    barrier: CompletionBarrier = collaborators["barrier"]
    dispositions: ResidualDispositionStore = collaborators["dispositions"]

    work_graph.upsert_node(
        node_id="roadmap:node-2",
        project_key=PROJECT,
        title="ship the thing",
        issue_id=ISSUE,
        deliverable="an obsolete deliverable",
        state="planned",
    )
    _bind_to_verification_gate(database, "roadmap:node-2")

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
        node_id="roadmap:follow-up-p2a",
    )
    with database.transaction() as connection:
        dispositions.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-new-scope-covers-node",
            follow_up=follow_up,
        )

    with database.transaction() as connection:
        verdict = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)
    assert verdict.result == "done"

    work_graph.upsert_node(
        node_id="roadmap:node-2",
        project_key=PROJECT,
        title="ship a DIFFERENT thing",
        issue_id=ISSUE,
        deliverable="a fresh required deliverable",
        state="running",
    )

    with database.transaction() as connection:
        verdict = barrier.check_in(connection, project_key=PROJECT, issue_id=ISSUE)
    assert verdict.result == "scope_required"
    assert verdict.reason == UNCOVERED_RESIDUALS
    assert [r.identity for r in verdict.inventory.blocking] == ["roadmap:node-2"]


def test_queue_complete_refuses_when_new_residual_appears_after_dispose_commits(
    database: Database, collaborators: dict[str, Any]
) -> None:
    """The split ``completion-dispose`` -> ``queue.complete`` flow fails
    closed when new work appears between the two transactions."""

    _seed_admitted_issue(database)
    _seed_claim(database, claim_id="claim-1")
    queue: QueueService = collaborators["queue"]
    barrier: CompletionBarrier = collaborators["barrier"]
    dispositions: ResidualDispositionStore = collaborators["dispositions"]

    decision = ResidualDecision(
        kind="obsolete", decided_by="operator-1", evidence={"predicate": "verified"}
    )
    with database.transaction() as connection:
        dispositions.apply_in(
            connection,
            project_key=PROJECT,
            issue_id=ISSUE,
            decision=decision,
            idempotency_key="k-obsolete-split-txn",
            reason="stale",
        )
    database.execute(
        "UPDATE work_claims SET state = 'closed' WHERE claim_id = 'claim-1'"
    )

    # New work appears in the gap between the CLI's disposition
    # transaction and the parent's own completion transaction.
    _seed_claim(database, claim_id="claim-2", cell_id="cell-2")

    queue.residual_check = lambda connection, project_key, issue_id: barrier.check_in(
        connection, project_key=project_key, issue_id=issue_id
    )
    with pytest.raises(ScopeRequired) as excinfo:
        queue.complete(ISSUE, reason="operator says done", evidence="linear")
    assert excinfo.value.reason == UNCOVERED_RESIDUALS

    issue_row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ).fetchone()
    assert str(issue_row["state"]) == IssueState.IN_DEVELOPMENT.value


# =====================================================================
# Reviewer correction, packet 3: writer authority returns to the
# Implementer at the moment a merge settles, even when the issue is
# held short of Done.
# =====================================================================


def _wire_leases(acceptance: Acceptance) -> WorktreeLeases:
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    return leases


def _register_lease(
    acceptance: Acceptance,
    leases: WorktreeLeases,
    *,
    issue_id: str,
    writer_role: str = "sol",
    submitted_candidate_sha: str | None = GOOD,
) -> Any:
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=issue_id,
            repo_path="/repo/demo",
            path=f"/repo/demo-{issue_id.lower()}",
            branch=f"feature/{issue_id.lower()}",
            remote="origin",
        )
    )
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_role = ?, "
            "submitted_candidate_sha = ? WHERE lease_id = ?",
            (writer_role, submitted_candidate_sha, lease.lease_id),
        )
    return lease


@pytest.mark.asyncio
async def test_writer_returns_to_fable_on_a_held_merge_before_same_scope(
    acceptance: Acceptance,
) -> None:
    """INFRA-322: the blocking residual is a genuine same-issue packet,
    not the issue's own claim."""

    _admit(acceptance, "ENG-9")
    _seed_packet(acceptance.database, state="reserved")
    acceptance.seat_cell(cell_id="cell-demo")
    barrier = _wire_completion_barrier(acceptance)
    leases = _wire_leases(acceptance)
    # INFRA-249: at-merge return semantics; CI custody is covered in test_reviews.
    acceptance.service.ci_policy = lambda _project: "none"
    _register_lease(acceptance, leases, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    # The candidate is merged, but the completion barrier holds the
    # issue short of Done -- write authority must ALREADY be back with
    # fable the moment the merge settled, not stranded on sol.
    assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW
    [lease] = leases.active("demo")
    assert lease.writer_role == "builder"
    assert lease.submitted_candidate_sha is None

    # A same_scope continuation now safely wakes the Implementer.
    decision = ResidualDecision(
        kind="same_scope", decided_by="operator-1", evidence={}
    )
    with acceptance.database.transaction() as connection:
        dispose_outcome = barrier.dispose_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            decision=decision,
            idempotency_key="k-writer-return-same-scope",
            brief="please finish the residual review comments",
        )
    assert dispose_outcome.assignment is not None
    acceptance.assignments.notify_committed(dispose_outcome.assignment)
    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT


@pytest.mark.asyncio
async def test_writer_return_on_hold_is_idempotent_across_replays(
    acceptance: Acceptance,
) -> None:
    _admit(acceptance, "ENG-9")
    _seed_claim(acceptance.database, issue_id="ENG-9", cell_id="cell-demo")
    _wire_completion_barrier(acceptance)
    leases = _wire_leases(acceptance)
    # INFRA-249: at-merge return semantics; CI custody is covered in test_reviews.
    acceptance.service.ci_policy = lambda _project: "none"
    _register_lease(acceptance, leases, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    [lease] = leases.active("demo")
    assert lease.writer_role == "builder"

    # A REPLAY of the after-merge projection must never attempt (or
    # fail) a second writer transfer -- the lease is already fable with
    # no submitted candidate recorded, ``_return_merged_writer_to_fable_in``'s
    # own no-op guard.
    record = acceptance.service._get("review:demo:evt-1")
    await acceptance.service._project_after_merge(record, reconciling=True)
    await acceptance.service._project_after_merge(record, reconciling=True)

    [lease_again] = leases.active("demo")
    assert lease_again.writer_role == "builder"
    assert lease_again.lease_id == lease.lease_id


def test_same_scope_refuses_writer_not_returned_when_stale_candidate_still_holds_it(
    database: Database, collaborators: dict[str, Any]
) -> None:
    """A stale candidate's writer transfer never happened (or was
    refused) -- ``_apply_same_scope`` must refuse rather than transfer
    another candidate's writer or dispatch duplicate work."""

    _seed_admitted_issue(database, state=IssueState.POST_MERGE_ACCEPTANCE.value)
    _seed_claim(database)
    _seed_project_cell(database)
    events = EventStore(database)
    queue = QueueService(database, events, registered_projects={PROJECT})
    work_graph = WorkGraphStore(database, events=events)
    assignments = LeadAssignments(database, events=events)
    leases = WorktreeLeases(database, events, now=lambda: NOW)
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
            "submitted_candidate_sha = ? WHERE lease_id = ?",
            ("stale-sha", lease.lease_id),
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
            idempotency_key="k-writer-not-returned",
        )
    assert excinfo.value.reason == WRITER_NOT_RETURNED
    assert database.scalar("SELECT count(*) FROM residual_dispositions") == 0
    assert database.scalar("SELECT count(*) FROM lead_assignments") == 0
    issue_row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ).fetchone()
    assert str(issue_row["state"]) == IssueState.POST_MERGE_ACCEPTANCE.value
    lease_row = database.execute(
        "SELECT writer_role FROM worktree_leases WHERE lease_id = ?",
        (lease.lease_id,),
    ).fetchone()
    assert str(lease_row["writer_role"]) == "sol"


# =====================================================================
# INFRA-322: the terminal ownership finalizer retires the issue's own
# routine ownership rows before the barrier is ever consulted, so a
# merge with no GENUINE remainder reaches Done in the same pass and
# never journals the barrier's own ``completion.scope_required``.
# =====================================================================


@pytest.mark.asyncio
async def test_terminal_ownership_settles_issue_owned_rows_with_no_genuine_remainder(
    acceptance: Acceptance,
) -> None:
    """With no genuine same-issue obligation left (no nonterminal
    packet, review, correction, owned child, or work node), the
    terminal ownership finalizer retires the issue's OWN live
    assignment and closes its OWN active claim on the same connection,
    immediately before the completion barrier runs -- so the issue
    reaches Done in that same pass, exactly one
    ``ownership.terminal_settled`` event is journaled, and the
    barrier's own ``completion.scope_required`` is never journaled for
    this routine, issue-owned ownership."""

    _admit(acceptance, "ENG-9")
    _seed_claim(acceptance.database, issue_id="ENG-9", cell_id="cell-demo")
    _seed_own_assignment(acceptance.database)
    _wire_completion_barrier(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE

    claim_row = acceptance.database.execute(
        "SELECT state FROM work_claims WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert str(claim_row["state"]) == "closed"

    assignment_row = acceptance.database.execute(
        "SELECT state FROM lead_assignments WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert str(assignment_row["state"]) == "superseded"

    assert _event_count(acceptance.database, "ownership.terminal_settled") == 1
    assert _event_count(acceptance.database, SCOPE_REQUIRED_EVENT) == 0
