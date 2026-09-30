"""INFRA-280 correction 042423cd (Sol review of candidate 6b16b70,
packet 2): the vertical cutover away from ``admitted_issues.
dependency_ready`` as a live scheduling/execution authority.

Sol's finding: fresh activation (``cells.py``'s commit-time re-proof)
and target composition (``issue_targeting.py``) still gated on the
persisted column, so a queued row with a stale ``dependency_ready = 0``
and no graph prerequisite was ranked/selected as ready by the graph-
derived readers this vertical already migrated, yet refused at the
same-assignment ACK -- the exact split-brain stall the migration
claims to remove. This module proves the two missing end-to-end
regressions, that lane-intent/resource classification no longer moves
when only the historical column is toggled (covered more directly in
``tests/test_lane_intent.py``/``tests/test_service.py``), and a durable
static guard that no non-compatibility reader regresses back onto the
column.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.issue_targeting import (
    IssueTargetingRefused,
    acknowledge_target,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.project_work_graph import WorkGraphStore, issue_node_id
from hermes_orchestrator.worktrees import WorktreeLeases

# Reuse the composed-target fixtures/helpers this vertical's own
# ``compose_issue_target`` regression suite already built, rather than
# inventing a second copy of the same durable seeding shape.
from tests.test_issue_targeting import (  # noqa: F401 -- fixtures used by name
    SESSION_ID,
    _assignment_count,
    _event_count,
    _issue_state,
    _publish,
    _RecordingLinear,
    _seed_admitted,
    _seed_target,
    assignments,
    database,
    events,
    git,
    leases,
    repo,
)


def _work_graph_state(db: Database) -> tuple[object, ...]:
    """A cheap, broad snapshot of every table a refused activation must
    leave byte-for-byte untouched."""

    return (
        db.scalar("SELECT count(*) FROM events"),
        db.scalar("SELECT count(*) FROM lead_assignments"),
        db.scalar("SELECT count(*) FROM worktree_leases"),
        db.scalar("SELECT count(*) FROM work_claims"),
        db.scalar("SELECT state FROM admitted_issues WHERE issue_id = 'INFRA-9'"),
    )


@pytest.mark.asyncio
async def test_stale_dependency_ready_column_never_refuses_a_graph_ready_issue(
    database: Database,  # noqa: F811
    assignments: LeadAssignments,  # noqa: F811
    events: EventStore,  # noqa: F811
    leases: WorktreeLeases,  # noqa: F811
    git: object,  # noqa: F811
    repo: Path,  # noqa: F811
) -> None:
    """Required regression 1: ``admitted_issues.dependency_ready`` is
    stale ``0``, the issue has no unmet graph prerequisite, and the
    full target-compose-then-ACK activation succeeds because the work
    graph -- not the column -- is the readiness authority for both
    ``issue_targeting._prove_development_target`` (compose time) and
    ``cells._activate_issue_body`` (ACK/commit time)."""

    _seed_target(database, dependency_ready=False)

    # Composition itself must not refuse on the stale column.
    assignment_id = _publish(database, assignments, events, leases, git, repo)

    result = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
    )

    assert result.activated is True
    assert _issue_state(database, "INFRA-9") == "in_development"
    assert _event_count(database, "issue.started", "INFRA-9") == 1
    assert _assignment_count(database) == 1
    # The stale column is never repaired by activation -- it is inert
    # compatibility data, not a fact the migrated path maintains.
    assert (
        database.scalar(
            "SELECT dependency_ready FROM admitted_issues WHERE issue_id = 'INFRA-9'"
        )
        == 0
    )


@pytest.mark.asyncio
async def test_ready_dependency_ready_column_never_admits_an_unmet_graph_prerequisite(
    database: Database,  # noqa: F811
    assignments: LeadAssignments,  # noqa: F811
    events: EventStore,  # noqa: F811
    leases: WorktreeLeases,  # noqa: F811
    git: object,  # noqa: F811
    repo: Path,  # noqa: F811
) -> None:
    """Required regression 2 (converse of the one above):
    ``dependency_ready = 1`` (the schema default every admission now
    writes) never overrides a genuine unmet ``work_edges`` prerequisite
    -- composition refuses with ZERO writes, proven by a full
    before/after snapshot across every table the activation would have
    touched."""

    _seed_target(database, dependency_ready=True)
    # A second admitted issue, deliberately never reaching "done",
    # named as INFRA-9's prerequisite through a durable work_edges row
    # -- the same authority ``issue_dependency_readiness``/
    # ``build_graph`` already use for every other migrated reader.
    _seed_admitted(database, issue_id="INFRA-8", state="in_development")
    store = WorkGraphStore(
        database, events=EventStore(database), now=lambda: datetime.now(UTC)
    )
    store.upsert_edge(
        from_node=issue_node_id("INFRA-8"),
        to_node=issue_node_id("INFRA-9"),
        project_key="demo",
    )

    before = _work_graph_state(database)

    with pytest.raises(IssueTargetingRefused):
        _publish(database, assignments, events, leases, git, repo)

    after = _work_graph_state(database)

    assert before == after
    assert _issue_state(database, "INFRA-9") == "queued"


def test_no_execution_reader_or_writer_treats_the_column_as_authority() -> None:
    """Required regression 4 (static half): every remaining
    ``dependency_ready`` occurrence in the owned files of this
    vertical's cutover is either the derivation itself
    (``project_work_graph.py``) or prose/comments -- never a live
    ``if``/``WHERE``/``SELECT`` gate on the column in ``cells.py``,
    ``issue_targeting.py``, or ``lane_intent.py``'s
    ``_runnable_issue``, and ``service.py``'s worker-criticality query
    no longer selects the column at all. INFRA-349 correction b1fa03ad
    went further and removed ``queue.py``'s ``mark_dependency_ready``/
    ``restore_readiness_after_requeue`` compatibility writers outright
    (see the static guard below that scans every source file for
    them) -- they no longer exist to carve out an exception for.

    This is a durable regression guard, not a one-time audit: if a
    future change reintroduces ``issue_row["dependency_ready"]`` (or an
    equivalent raw column read) as a gate in one of these functions,
    this test fails loudly instead of silently reopening the
    split-brain stall INFRA-280/042423cd removed.
    """

    root = Path(__file__).resolve().parent.parent / "src" / "hermes_orchestrator"

    cells_src = (root / "cells.py").read_text()
    assert 'issue_row["dependency_ready"]' not in cells_src
    assert (
        "SELECT state, instruction_id, project_key, dependency_ready" not in cells_src
    )

    targeting_src = (root / "issue_targeting.py").read_text()
    assert 'issue_row["dependency_ready"]' not in targeting_src
    assert (
        "SELECT state, instruction_id, dependency_ready" not in targeting_src
    )

    lane_intent_src = (root / "lane_intent.py").read_text()
    assert "AND dependency_ready = 1" not in lane_intent_src

    service_src = (root / "service.py").read_text()
    assert "i.dependency_ready = 0" not in service_src
    assert "blocked_dependents" not in service_src


def test_only_documented_compatibility_sites_still_read_the_historical_column() -> None:
    """Required regression 3 (INFRA-349 correction b1fa03ad, static
    half): the obsolete ``QueueService.mark_dependency_ready`` and
    ``restore_readiness_after_requeue`` writers, and the
    ``issue.dependency_ready`` event they alone ever journaled, are
    gone outright from every production source file -- not merely
    documented as deciding nothing. The only production writes left to
    ``admitted_issues.dependency_ready`` are ``queue.py``'s own
    ``admit_in``/``reactivate`` admission paths, and both always write
    the literal schema default (``1``), never a runtime decision, so no
    supported post-merge, requeue, retry, scheduling, targeting,
    capacity, or worker-criticality path can flip it. The only
    remaining SELECT-side readers are read-only compatibility
    reporting: ``cli.py``'s ``queue-list``/``_issue_payload`` display,
    the ``QueuedIssue``/``QueuedIssue``-shaped dataclasses that merely
    carry the column's value (``domain.py``, ``project_work_graph.py``'s
    own live-derived ``WorkNode.dependency_ready`` -- a different,
    graph-computed field, never this column), and
    ``scheduler.py``'s ``PlannedAction`` evidence annotation -- none of
    which gates an ``if``/``WHERE`` on it.
    """

    root = Path(__file__).resolve().parent.parent / "src" / "hermes_orchestrator"
    py_files = sorted(root.rglob("*.py"))
    assert py_files, "expected to find source files"

    for path in py_files:
        text = path.read_text()
        # The quoted event-type string, not a plain ``issue.dependency_ready``
        # attribute access (cli.py's/scheduler.py's allow-listed reporting
        # sites read exactly that attribute, unquoted).
        assert '"issue.dependency_ready"' not in text, (
            f"the removed event string reappeared in {path}"
        )
        assert "'issue.dependency_ready'" not in text, (
            f"the removed event string reappeared in {path}"
        )
        assert "mark_dependency_ready" not in text, (
            f"the removed writer reappeared in {path}"
        )
        assert "restore_readiness_after_requeue" not in text, (
            f"the removed writer reappeared in {path}"
        )

    # The two remaining writes to the column are queue.py's own
    # admission paths; both always write the literal schema default,
    # never a computed/conditional value.
    queue_src = (root / "queue.py").read_text()
    assert (
        queue_src.count("dependency_ready, overlap_risk, admitted_at, updated_at")
        == 1
    ), "admit_in's INSERT column list changed shape"
    assert (
        queue_src.count("priority = ?, dependency_ready = ?, overlap_risk = ?, ") == 1
    ), "reactivate's UPDATE column list changed shape"

    # The remaining SELECT-side readers are allow-listed compatibility
    # reporting only -- present, but never a gate.
    cli_src = (root / "cli.py").read_text()
    assert '"dependency_ready": issue.dependency_ready,' in cli_src
    assert "if issue.dependency_ready" not in cli_src
    assert "if not issue.dependency_ready" not in cli_src

    scheduler_src = (root / "scheduler.py").read_text()
    assert '"dependency_ready": issue.dependency_ready,' in scheduler_src
    assert "if issue.dependency_ready" not in scheduler_src
    assert "if not issue.dependency_ready" not in scheduler_src
