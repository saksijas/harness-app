"""The durable project-completion contract (INFRA-215)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_driver import batch_status, replenishment_targets
from hermes_orchestrator.project_work_graph import WorkGraphStore, issue_node_id

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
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
    state: str = "queued",
    dependency_ready: int = 1,
    priority: int = 1,
    admitted_at: str = NOW_ISO,
    overlap_risk: int = 0,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                issue_id,
                project_key,
                priority,
                state,
                f"chat-{issue_id}",
                dependency_ready,
                overlap_risk,
                admitted_at,
                admitted_at,
            ),
        )


def seed_builder_attempt(
    database: Database,
    issue_id: str,
    *,
    project_key: str = "demo",
    cell_id: str = "cell-demo",
    session_id: str | None = None,
    child_id: str | None = None,
) -> None:
    """Durably occupy ONE Builder worker slot (INFRA-359): an ACTIVE
    ``project_cells`` row bound to a session, plus a live
    ``lead_children`` execution for that session. Also opens the
    development work claim so the attempt still shows up on the
    claim-retention axis, exactly like a real activation.

    INFRA-359: worker capacity is now purely per-EXECUTION
    (``execution_occupancy.active_workers`` reads ``project_cells`` +
    ``lead_children`` + ``subagent_packets`` only) -- a work claim
    alone, without a live execution, no longer occupies a slot.
    """

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.work_claims import WorkClaims

    resolved_session_id = session_id or f"session-{issue_id}"
    resolved_child_id = child_id or f"child-{issue_id}"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "session_id, created_at, updated_at) VALUES (?, ?, 'active', "
            "?, ?, ?)",
            (cell_id, project_key, resolved_session_id, NOW_ISO, NOW_ISO),
        )
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, "
            "state, started_at, completed_at, tool_use_id) VALUES "
            "(?, ?, 1, 'started', ?, NULL, NULL)",
            (resolved_session_id, resolved_child_id, NOW_ISO),
        )
    WorkClaims(database, events=EventStore(database)).open(
        project_key=project_key,
        issue_id=issue_id,
        cell_id=cell_id,
        role="development",
    )


def seed_lease(
    database: Database,
    *,
    issue_id: str,
    project_key: str = "demo",
    state: str = "active",
    lease_id: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, "
            "updated_at) VALUES (?, ?, ?, '/repo', '/repo/wt', 'feature/x', "
            "'origin', ?, ?, ?)",
            (
                lease_id or f"lease-{issue_id}",
                project_key,
                issue_id,
                state,
                NOW_ISO,
                NOW_ISO,
            ),
        )


def seed_correction(
    database: Database,
    *,
    correction_id: str,
    project_key: str = "demo",
    issue_id: str = "INFRA-1",
    state: str = "pending",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections(correction_id, project_key, "
            "issue_id, source, repository, branch, pr_number, "
            "reviewed_sha, packets_json, state, created_at) VALUES "
            "(?, ?, ?, 'sol', 'acme/repo', 'main', 1, 'sha0', '[]', "
            "?, ?)",
            (correction_id, project_key, issue_id, state, NOW_ISO),
        )


def seed_wake_delivery(
    database: Database,
    *,
    event_id: str,
    project_key: str = "demo",
    issue_id: str = "INFRA-1",
    state: str = "pending",
    candidate_sha: str = "c" * 40,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries(project_key, event_id, status, "
            "issue_id, candidate_sha, base_sha, branch, manifest_path, "
            "manifest_digest, manifest_device, manifest_inode, "
            "manifest_size, manifest_mtime_ns, manifest_mode, state, "
            "created_at, updated_at) VALUES (?, ?, 'open', ?, ?, 'base', "
            "'main', '/tmp/manifest', 'digest', 0, 0, 0, 0, 0, ?, ?, ?)",
            (
                project_key,
                event_id,
                issue_id,
                candidate_sha,
                state,
                NOW_ISO,
                NOW_ISO,
            ),
        )


def seed_merge_settlement(
    database: Database,
    *,
    settlement_id: str,
    project_key: str = "demo",
    issue_id: str = "INFRA-1",
    state: str = "recorded",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO merge_settlements(settlement_id, project_key, "
            "issue_id, event_id, repository, branch, pr_number, base_sha, "
            "candidate_sha, thread_id, thread_generation, "
            "manifest_version, path, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'acme/repo', 'main', 1, 'base', "
            "'candidate', 'thread-1', 1, 1, 'guarded', ?, ?, ?)",
            (
                settlement_id,
                project_key,
                issue_id,
                f"evt-{settlement_id}",
                state,
                NOW_ISO,
                NOW_ISO,
            ),
        )


def seed_submitted_verdict(
    database: Database,
    *,
    event_id: str,
    project_key: str = "demo",
    issue_id: str = "INFRA-1",
    state: str = "submitted",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO submitted_verdicts(event_id, project_key, "
            "issue_id, candidate_sha, reviewed_thread_id, "
            "reviewed_generation, verdict_json, state, created_at, "
            "updated_at) VALUES (?, ?, ?, 'candidate', 'thread-1', 1, "
            "'{}', ?, ?, ?)",
            (event_id, project_key, issue_id, state, NOW_ISO, NOW_ISO),
        )


def seed_operator_decision(
    database: Database,
    *,
    decision_id: str,
    issue_id: str,
    project_key: str = "demo",
    status: str = "pending",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO operator_decisions(decision_id, issue_id, "
            "project_key, cell_id, session_id, actor, choice, status, "
            "recorded_at) VALUES (?, ?, ?, 'cell-demo', 'session-1', "
            "'lead', 'proceed', ?, ?)",
            (decision_id, issue_id, project_key, status, NOW_ISO),
        )


def test_batch_is_complete_only_when_all_issues_terminal_and_nothing_pending(
    database: Database,
) -> None:
    """Every admitted issue terminal and every pending count at zero is
    complete; a live lease or a pending correction on an otherwise
    fully-terminal batch keeps it incomplete."""

    seed_issue(database, "INFRA-1", state="done")

    status = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert status.complete is True
    assert status.next_action == "complete"

    seed_lease(database, issue_id="INFRA-1")
    status = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert status.complete is False
    assert status.live_leases == 1

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed' "
            "WHERE issue_id = 'INFRA-1'"
        )
    status = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert status.complete is True

    seed_correction(database, correction_id="corr-1", issue_id="INFRA-1")
    status = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert status.complete is False
    assert status.pending_corrections == 1


def test_next_action_replenish_lists_runnable_up_to_headroom(
    database: Database,
) -> None:
    """Seven runnable issues and one already occupying a development
    lane leaves headroom for five -- exactly those five, ranked, are
    named in ``next_action``, though ``runnable`` itself lists all
    seven."""

    for index in range(1, 8):
        seed_issue(
            database,
            f"INFRA-{index}",
            admitted_at=f"2026-09-01T12:00:0{index}+00:00",
        )
    seed_issue(database, "INFRA-100", state="in_development")
    seed_builder_attempt(database, "INFRA-100")

    status = batch_status(database, "demo", now=NOW, slot_limit=6)

    assert len(status.runnable) == 7
    assert status.next_action == "replenish:INFRA-1,INFRA-2,INFRA-3,INFRA-4,INFRA-5"


def test_next_action_awaits_review_when_only_candidates_pending(
    database: Database,
) -> None:
    """An issue held in review with a candidate still in flight through
    the reviewer pipeline, and nothing runnable, awaits review."""

    seed_issue(database, "INFRA-1", state="review")
    seed_wake_delivery(database, event_id="evt-1", issue_id="INFRA-1")

    status = batch_status(database, "demo", now=NOW, slot_limit=6)

    assert status.runnable == ()
    assert status.pending_candidates == 1
    assert status.next_action == "await_review"
    assert status.complete is False


def test_pending_candidates_agrees_with_explains_own_wake_classification(
    database: Database,
) -> None:
    """Reviewer correction (one definition of a pending candidate wake):
    ``batch_status.pending_candidates`` and ``explain.py``'s per-wake
    classification both count against the SAME
    :data:`PENDING_CANDIDATE_WAKE_STATES` constant -- proved here on one
    shared fixture spanning every real ``wake_deliveries.state`` value,
    so the two surfaces can never disagree."""

    from hermes_orchestrator import explain
    from hermes_orchestrator.project_driver import PENDING_CANDIDATE_WAKE_STATES
    from hermes_orchestrator.transport_state import WAKE_DELIVERY_STATES

    states = sorted(WAKE_DELIVERY_STATES)
    for index, state in enumerate(states, start=1):
        seed_issue(database, f"INFRA-{index}", state="review")
        seed_wake_delivery(
            database,
            event_id=f"evt-{index}",
            issue_id=f"INFRA-{index}",
            state=state,
            candidate_sha=f"{index:02x}" * 20,
        )

    status = batch_status(database, "demo", now=NOW, slot_limit=6)
    expected = sum(1 for state in states if state in PENDING_CANDIDATE_WAKE_STATES)
    assert expected > 0
    assert status.pending_candidates == expected

    facts, _seats, _fences, _blocks = explain.load_project_facts(
        database, "demo", now=NOW, slot_limit=6
    )
    from_explain = sum(
        1
        for issue_facts in facts.values()
        for wake in issue_facts.wakes
        if wake.state in PENDING_CANDIDATE_WAKE_STATES
    )
    assert from_explain == status.pending_candidates


def test_blocker_names_pending_operator_decision(database: Database) -> None:
    """The sole otherwise-runnable issue is held by a pending operator
    decision: it is excluded from ``runnable``, and both the blocker and
    the next action name it."""

    seed_issue(database, "INFRA-1")
    seed_operator_decision(database, decision_id="dec-1", issue_id="INFRA-1")

    status = batch_status(database, "demo", now=NOW, slot_limit=6)

    assert status.runnable == ()
    assert status.blocker == "operator_decision:INFRA-1"
    assert status.next_action == "await_operator_decision:INFRA-1"
    assert status.complete is False


def test_a_paused_project_reports_the_pause_not_replenish_or_no_work(
    database: Database,
) -> None:
    """INFRA-410: the Batch panel's ``next_action``/``blocker`` come
    from here, so a deliberately wound-down project must not be told to
    dispatch to itself -- and must not read as the "no work" this
    issue's acceptance forbids. Proved in both directions: with a
    runnable issue (which otherwise says ``replenish:...``) and with
    nothing admitted at all (which otherwise says
    ``idle:no_admitted_work``)."""

    from hermes_orchestrator.project_pauses import ProjectPauses

    pauses = ProjectPauses(database, events=EventStore(database))

    empty = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert empty.next_action == "idle:no_admitted_work"
    assert empty.blocker is None

    pause = pauses.pause("demo", reason="wind-down", actor="operator:jesse")

    paused_empty = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert paused_empty.next_action == pause.describe()
    assert paused_empty.blocker == "project_paused"

    seed_issue(database, "INFRA-1")

    paused_runnable = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert paused_runnable.runnable == ("INFRA-1",)
    assert paused_runnable.next_action == pause.describe()
    assert "replenish" not in paused_runnable.next_action
    assert paused_runnable.blocker == "project_paused"

    assert pauses.resume("demo", actor="operator:jesse") is not None

    resumed = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert resumed.next_action == "replenish:INFRA-1"
    assert resumed.blocker is None


def test_a_pause_does_not_blank_a_pending_operator_decision(
    database: Database,
) -> None:
    """INFRA-410 second critique: the pause takes ``next_action``, not
    ``blocker``. A project wound down with an operator decision pending
    still owes that answer -- it is what makes it dispatchable again on
    resume -- so the one field that names it must keep naming it."""

    from hermes_orchestrator.project_pauses import ProjectPauses

    seed_issue(database, "INFRA-1")
    seed_operator_decision(database, decision_id="dec-1", issue_id="INFRA-1")
    pauses = ProjectPauses(database, events=EventStore(database))

    pause = pauses.pause("demo", reason="wind-down", actor="operator:jesse")

    status = batch_status(database, "demo", now=NOW, slot_limit=6)

    assert status.next_action == pause.describe()
    assert status.blocker == "operator_decision:INFRA-1"

    assert pauses.resume("demo", actor="operator:jesse") is not None

    resumed = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert resumed.next_action == "await_operator_decision:INFRA-1"
    assert resumed.blocker == "operator_decision:INFRA-1"


def test_runnable_excludes_a_graph_unresolved_prerequisite_and_recovers(
    database: Database,
) -> None:
    """INFRA-280: readiness is derived from the work graph's own
    prerequisite edges (``project_work_graph.issue_dependency_readiness``),
    never the persisted ``dependency_ready`` column. INFRA-2 is seeded
    with the column set OPPOSITE its derived value (ready, ``1``) to
    prove neither ``runnable`` nor ``replenishment_targets`` ever
    consults it -- it is excluded until its prerequisite, INFRA-1,
    reaches ``done``.
    """

    seed_issue(database, "INFRA-1", state="queued")
    seed_issue(database, "INFRA-2", state="queued", dependency_ready=1)
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_edge(
        from_node=issue_node_id("INFRA-1"),
        to_node=issue_node_id("INFRA-2"),
        project_key="demo",
    )

    status = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert status.runnable == ("INFRA-1",)
    assert replenishment_targets(database, "demo", now=NOW,
        slot_limit=6,
    ) == ("INFRA-1",)

    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = 'INFRA-1'"
        )

    status = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert status.runnable == ("INFRA-2",)
    assert replenishment_targets(database, "demo", now=NOW,
        slot_limit=6,
    ) == ("INFRA-2",)


def test_batch_never_includes_unadmitted_issues(database: Database) -> None:
    """A different project's admitted issues never leak into this
    project's batch, in any field."""

    seed_issue(database, "INFRA-1", project_key="demo", state="done")
    seed_issue(database, "OTHER-1", project_key="other", state="queued")
    seed_wake_delivery(
        database, event_id="evt-other", project_key="other", issue_id="OTHER-1"
    )

    status = batch_status(database, "demo", now=NOW, slot_limit=6)

    assert status.admitted == ("INFRA-1",)
    assert status.terminal == ("INFRA-1",)
    assert status.active == ()
    assert status.runnable == ()
    assert status.pending_candidates == 0
    assert status.complete is True


# --- INFRA-402: informational decisions never hold the runnable ranking ----


def test_infra_402_watchdog_uncertain_decision_never_holds_the_runnable_ranking(
    database: Database,
) -> None:
    """``batch_status`` / ``replenishment_targets`` are pure reads: with
    a pending ``response_watchdog_uncertain`` decision the issue stays
    runnable and replenishable, exactly as with no decision at all, and
    the decision is never reported as the project's blocker."""

    from tests.decision_gate_support import WATCHDOG_UNCERTAIN, seed_decision

    seed_issue(database, "INFRA-1")
    baseline = batch_status(database, "demo", now=NOW, slot_limit=6)
    baseline_targets = replenishment_targets(
        database, "demo", now=NOW, slot_limit=6
    )
    seed_decision(database, issue_id="INFRA-1", category=WATCHDOG_UNCERTAIN)

    status = batch_status(database, "demo", now=NOW, slot_limit=6)

    assert status == baseline
    assert status.runnable == ("INFRA-1",)
    assert status.blocker is None
    assert status.next_action == "replenish:INFRA-1"
    assert (
        replenishment_targets(database, "demo", now=NOW, slot_limit=6)
        == baseline_targets
        == ("INFRA-1",)
    )


@pytest.mark.parametrize(
    "category",
    [
        None,
        "authority",
        "coordinator_action",
        "response_watchdog_login_expired",
        "response_watchdog_destination_refused",
        "response_watchdog_identity_unverified",
    ],
)
def test_infra_402_every_other_pending_decision_still_holds_the_runnable_ranking(
    database: Database, category: str | None
) -> None:
    from tests.decision_gate_support import (
        WATCHDOG_UNCERTAIN,
        full_dump,
        seed_decision,
    )

    seed_issue(database, "INFRA-1")
    # An informational decision beside the gating one never masks it.
    seed_decision(database, issue_id="INFRA-1", category=WATCHDOG_UNCERTAIN)
    seed_decision(database, issue_id="INFRA-1", category=category)
    before = full_dump(database)

    status = batch_status(database, "demo", now=NOW, slot_limit=6)

    assert status.runnable == ()
    assert status.blocker == "operator_decision:INFRA-1"
    assert status.next_action == "await_operator_decision:INFRA-1"
    assert replenishment_targets(database, "demo", now=NOW, slot_limit=6) == ()
    assert full_dump(database) == before
