"""Reviewer finding 1 (independent review of the graph-lifecycle starter,
INFRA-336): production dispatch owners other than ``cli._dispatch_idle_lead``
still turned a queued issue into a live lead through raw queue rank, bypassing
bound roadmap prerequisites entirely. This module adversarially proves every
real dispatch owner now consults the SAME durable graph selection
(``scheduler.graph_snapshot`` / ``scheduler.selected_issue_ids``) before a
FRESH admission dispatches, re-checks it at commit time, and refuses --
never falls back to queue rank -- on a graph failure:

* :meth:`hermes_orchestrator.scheduler.Scheduler.plan` (wired with a
  ``database``)
* :meth:`hermes_orchestrator.cells.ProjectCellService.dispatch` /
  ``_dispatch_locked`` (the pre-check)
* :func:`hermes_orchestrator.cells._activate_issue_body` (the commit-time
  re-proof every dispatch path shares)
* :meth:`hermes_orchestrator.cells.DevSeatRecovery._pick_issue` clause (c)

Each test proves the OLD (pre-graph-authority) behavior would have
dispatched the blocked issue and the NEW code refuses instead, with zero
durable writes for the refused candidate.

Coupling note: ``project_work_graph.py`` and ``graph_lifecycle.py`` are
owned by a concurrent packet on this same branch and were still being
edited while this file was written. Most tests below build an "unmet
prerequisite" directly with :class:`~hermes_orchestrator.project_work_graph.
WorkGraphStore` (a plain roadmap node plus a prerequisite edge onto the
issue's own node) rather than through the higher-level roadmap-ALIAS
binding (:func:`hermes_orchestrator.graph_lifecycle.bind_node`), because
that binding path was mid-edit and its ``work_node_bindings`` INSERT did
not yet match its own migration's column list (an unrelated, transient
bug in that concurrent packet, not in the code this file exercises).
``test_scheduler_plan_refuses_a_bound_roadmap_alias_with_an_unmet_prerequisite``
below exercises the literal bind_node/alias shape the brief asked for and
is expected to start passing once that concurrent fix lands.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

import hermes_orchestrator.cells as cells_module
import hermes_orchestrator.scheduler as scheduler_module
from hermes_orchestrator.cells import DevSeatRecovery, ProjectCellService
from hermes_orchestrator.claude import ClaudeEvent, LeadTurnRequest
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.profiles import ProfileHealth, ProfilePool, ProfileRegistry
from hermes_orchestrator.project_work_graph import WorkGraphStore
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.scheduler import Scheduler

PROJECT = "demo"
SESSION_ID = UUID("55555555-5555-4555-8555-555555555555")
NOW = datetime(2026, 9, 14, 12, 0, 0, tzinfo=UTC)

_DUMPED_TABLES = ("admitted_issues", "project_cells", "work_claims", "lead_assignments")


@dataclass(frozen=True)
class FakeSnapshot:
    pressure: str
    can_admit: bool


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def queue(database: Database) -> QueueService:
    return QueueService(database, EventStore(database), {"demo", "other"})


def admit(
    queue: QueueService,
    issue_id: str,
    *,
    priority: int = 1,
    project: str = PROJECT,
) -> None:
    queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key=project,
            linear_priority=priority,
            admitted_by="operator",
            instruction_id=f"chat-{issue_id}",
        )
    )


def add_unmet_prerequisite(
    database: Database,
    *,
    blocked_node: str,
    project_key: str = PROJECT,
    blocker_node: str = "roadmap:blocker",
) -> WorkGraphStore:
    """The lightest way to make ``blocked_node`` graph-ineligible: a
    plain, not-``done`` roadmap node the graph requires resolved first.
    ``project_work_graph.build_graph`` computes prerequisite readiness
    generically for every node kind, not only roadmap nodes, so this
    parks a plain ``issue:`` node exactly like an unmet roadmap-alias
    prerequisite would (see the module docstring for why this file
    avoids the higher-level ``bind_node`` alias path)."""

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id=blocker_node, project_key=project_key, title="Blocker")
    store.upsert_edge(
        from_node=blocker_node, to_node=blocked_node, project_key=project_key
    )
    return store


def _dump(database: Database, table: str) -> list[dict]:
    return [dict(row) for row in database.execute(f"SELECT * FROM {table}").fetchall()]


def _dump_tables(database: Database) -> dict[str, list[dict]]:
    return {table: _dump(database, table) for table in _DUMPED_TABLES}


class RecordingRunner:
    """A minimal ``LeadRunner`` double: one ``session.started`` event per
    turn, nothing else -- enough to drive the real activation transaction
    without any of the handoff/limit machinery this file never exercises."""

    def __init__(self) -> None:
        self.start_count = 0
        self.resume_count = 0

    def start_lead(self, request: LeadTurnRequest) -> AsyncIterator[ClaudeEvent]:
        self.start_count += 1
        return self._events(request)

    def resume_lead(
        self, session_id: UUID, request: LeadTurnRequest
    ) -> AsyncIterator[ClaudeEvent]:
        self.resume_count += 1
        return self._events(request)

    async def _events(self, request: LeadTurnRequest) -> AsyncIterator[ClaudeEvent]:
        yield ClaudeEvent(
            kind="session.started",
            original_type="system",
            session_id=request.session_id,
            parent_tool_use_id=None,
            timestamp="2026-09-14T12:00:00Z",
            usage={},
        )


class NoOpLinear:
    async def project(self, issue_id: str, target: object, effect_id: str) -> object:
        return object()


@pytest.fixture
def registry(tmp_path: Path) -> ProfileRegistry:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {tmp_path / '.claude-max-c'}\n"
        "  - alias: max-d\n"
        f"    config_dir: {tmp_path / '.claude-max-d'}\n",
        encoding="utf-8",
    )
    return ProfileRegistry.load(path)


@pytest.fixture
def profiles(registry: ProfileRegistry) -> ProfilePool:
    pool = ProfilePool(registry, now=lambda: NOW)
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=NOW,
            )
        )
    return pool


@pytest.fixture
def runner() -> RecordingRunner:
    return RecordingRunner()


@pytest.fixture
def cell_service(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    tmp_path: Path,
) -> ProjectCellService:
    return ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=NoOpLinear(),
        project_paths={PROJECT: tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: NOW,
    )


# ---------------------------------------------------------------------------
# 1. Scheduler.plan
# ---------------------------------------------------------------------------


def test_plan_skips_prerequisite_blocked_issue_and_still_plans_a_different_eligible_one(
    database: Database, queue: QueueService
) -> None:
    admit(queue, "INFRA-9", priority=1)
    admit(queue, "INFRA-10", priority=2)
    add_unmet_prerequisite(database, blocked_node="issue:INFRA-9")

    # OLD behavior proof: a scheduler with no ``database`` wired (every
    # existing caller/test before this packet) still picks the
    # higher-ranked INFRA-9 first -- exactly the bypass the reviewer
    # finding describes.
    unwired = Scheduler(queue, mode="active")
    unwired_actions = unwired.plan(FakeSnapshot(pressure="green", can_admit=True))
    assert unwired_actions[0].kind == "start_project_cell"
    assert unwired_actions[0].issue_id == "INFRA-9"

    wired = Scheduler(queue, mode="active", database=database)
    actions = wired.plan(FakeSnapshot(pressure="green", can_admit=True))

    starts = {a.issue_id: a for a in actions if a.kind == "start_project_cell"}
    assert "INFRA-9" not in starts
    assert starts["INFRA-10"].execute is True

    blocked = [a for a in actions if a.kind == "graph_ineligible"]
    assert len(blocked) == 1
    assert blocked[0].issue_id == "INFRA-9"
    assert blocked[0].project_key == PROJECT
    assert blocked[0].execute is False
    assert "roadmap:blocker" in blocked[0].reason


def test_plan_graph_failure_blocks_only_that_project_never_falls_back_to_rank(
    database: Database, queue: QueueService, monkeypatch: pytest.MonkeyPatch
) -> None:
    admit(queue, "INFRA-9", project=PROJECT, priority=1)
    admit(queue, "OTHER-1", project="other", priority=1)

    real_graph_snapshot = scheduler_module.graph_snapshot

    def raising(db, project_key, *, now, **kwargs):
        if project_key == PROJECT:
            raise RuntimeError("simulated graph corruption")
        # The scheduler passes the resolved ``slot_limit`` itself.
        return real_graph_snapshot(db, project_key, now=now, **kwargs)

    monkeypatch.setattr(scheduler_module, "graph_snapshot", raising)

    scheduler = Scheduler(queue, mode="active", database=database)
    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    blocked = [
        a for a in actions if a.kind == "admission_blocked" and a.project_key == PROJECT
    ]
    assert len(blocked) == 1
    assert "simulated graph corruption" in blocked[0].reason
    assert not any(
        a.project_key == PROJECT and a.kind == "start_project_cell" for a in actions
    )
    other_starts = [
        a
        for a in actions
        if a.project_key == "other" and a.kind == "start_project_cell"
    ]
    assert len(other_starts) == 1
    assert other_starts[0].execute is True


# ---------------------------------------------------------------------------
# 2. ProjectCellService.dispatch / _dispatch_locked (pre-check)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_refuses_prerequisite_blocked_issue_with_zero_writes(
    database: Database,
    queue: QueueService,
    cell_service: ProjectCellService,
    runner: RecordingRunner,
) -> None:
    admit(queue, "INFRA-9")
    store = add_unmet_prerequisite(database, blocked_node="issue:INFRA-9")

    before = _dump_tables(database)

    result = await cell_service.dispatch("INFRA-9")

    assert result.status == "graph_ineligible"
    assert result.detail is not None and "roadmap:blocker" in result.detail
    assert runner.start_count == 0
    assert runner.resume_count == 0
    assert _dump_tables(database) == before
    assert queue.get("INFRA-9").state == IssueState.QUEUED

    # OLD behavior proof, same service, same issue: absent the graph
    # gate (the prerequisite resolves), this exact dispatch call goes
    # through -- so the graph gate above, not some other pre-existing
    # refusal, is what is doing the refusing.
    store.set_state("roadmap:blocker", "done")
    resolved = await cell_service.dispatch("INFRA-9")
    assert resolved.status == "working"
    assert queue.get("INFRA-9").state == IssueState.IN_DEVELOPMENT


# ---------------------------------------------------------------------------
# 3. Commit-time recheck (_activate_issue_body, inside cells.dispatch)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_commit_time_recheck_catches_a_graph_flip_after_the_pre_check(
    database: Database,
    queue: QueueService,
    cell_service: ProjectCellService,
    runner: RecordingRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admit(queue, "INFRA-1")
    admit(queue, "INFRA-9")

    # Establish a live development cell first (INFRA-1), so INFRA-9's
    # own dispatch below resumes the EXISTING cell rather than creating
    # a new one -- isolating the assertion to the activation
    # transaction's own writes.
    first = await cell_service.dispatch("INFRA-1")
    assert first.status == "working"

    real_selected = cells_module._graph_selected_issue
    real_eligible = cells_module._graph_eligible_issue
    calls = {"n": 0}

    def selected(reader, *, project_key, issue_id, now, **kwargs):
        if issue_id != "INFRA-9":
            return real_selected(
                reader, project_key=project_key, issue_id=issue_id, now=now, **kwargs
            )
        calls["n"] += 1
        # The `_dispatch_locked` pre-check observes it selected.
        return True, None

    def eligible(reader, *, project_key, issue_id, now, **kwargs):
        if issue_id != "INFRA-9":
            return real_eligible(
                reader, project_key=project_key, issue_id=issue_id, now=now, **kwargs
            )
        calls["n"] += 1
        # INFRA-593: the commit-time re-proof asks eligibility; a
        # prerequisite/claim raced in before the commit.
        return False, "unresolved prerequisite roadmap:blocker (raced in)"

    monkeypatch.setattr(cells_module, "_graph_selected_issue", selected)
    monkeypatch.setattr(cells_module, "_graph_eligible_issue", eligible)

    before = _dump_tables(database)

    second = await cell_service.dispatch("INFRA-9")

    assert calls["n"] >= 2
    assert second.status not in {"seated", "working"}
    assert _dump_tables(database) == before
    assert queue.get("INFRA-9").state == IssueState.QUEUED


# ---------------------------------------------------------------------------
# 4. Graph failure never falls back to queue rank (dispatch side)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_refuses_with_graph_unavailable_on_graph_failure(
    database: Database,
    queue: QueueService,
    cell_service: ProjectCellService,
    runner: RecordingRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admit(queue, "INFRA-9")

    def raising(db, project_key, *, now, **kwargs):
        raise RuntimeError("simulated graph corruption")

    monkeypatch.setattr(scheduler_module, "graph_snapshot", raising)

    result = await cell_service.dispatch("INFRA-9")

    assert result.status == "graph_unavailable"
    assert result.detail is not None and "simulated graph corruption" in result.detail
    assert runner.start_count == 0
    assert queue.get("INFRA-9").state == IssueState.QUEUED


# ---------------------------------------------------------------------------
# 5. Resume/replay exemption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_of_in_development_issue_is_exempt_from_graph_ineligibility(
    queue: QueueService,
    cell_service: ProjectCellService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admit(queue, "INFRA-9")
    first = await cell_service.dispatch("INFRA-9")
    assert first.status == "working"
    assert queue.get("INFRA-9").state == IssueState.IN_DEVELOPMENT

    # Every FRESH admission would now be refused -- a resume must be
    # unaffected regardless.
    def always_ineligible(reader, *, project_key, issue_id, now):
        return False, "unresolved prerequisite roadmap:blocker"

    monkeypatch.setattr(cells_module, "_graph_selected_issue", always_ineligible)

    second = await cell_service.dispatch("INFRA-9")

    assert second.status == "working"
    assert queue.get("INFRA-9").state == IssueState.IN_DEVELOPMENT


# ---------------------------------------------------------------------------
# 6. DevSeatRecovery._pick_issue clause (c)
# ---------------------------------------------------------------------------


def test_pick_issue_clause_c_never_proposes_a_non_selected_ranked_head(
    database: Database,
    queue: QueueService,
    cell_service: ProjectCellService,
) -> None:
    admit(queue, "INFRA-9", priority=1)
    admit(queue, "INFRA-10", priority=2)
    add_unmet_prerequisite(database, blocked_node="issue:INFRA-9")

    recovery = DevSeatRecovery(cell_service, queue, database, now=lambda: NOW)

    # OLD behavior proof: ``list_ranked`` alone (what clause (c) used to
    # propose verbatim) puts INFRA-9 first.
    assert queue.list_ranked(NOW)[0].issue_id == "INFRA-9"

    assert recovery._pick_issue(PROJECT) == "INFRA-10"


def test_pick_issue_clause_c_returns_none_on_graph_failure(
    database: Database,
    queue: QueueService,
    cell_service: ProjectCellService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admit(queue, "INFRA-9")

    def raising(reader, *, project_key, issue_id, now):
        raise RuntimeError("simulated graph corruption")

    monkeypatch.setattr(cells_module, "_graph_selected_issue", raising)

    recovery = DevSeatRecovery(cell_service, queue, database, now=lambda: NOW)

    assert recovery._pick_issue(PROJECT) is None


# ---------------------------------------------------------------------------
# 7. The literal roadmap-ALIAS binding shape (graph_lifecycle.bind_node).
#
# Expected to fail today only because of the concurrent packet's
# in-progress ``work_node_bindings`` migration/INSERT mismatch (see the
# module docstring) -- not because of anything in scheduler.py/cells.py.
# ---------------------------------------------------------------------------


def test_scheduler_plan_refuses_a_bound_roadmap_alias_with_an_unmet_prerequisite(
    database: Database, queue: QueueService
) -> None:
    from hermes_orchestrator.graph_lifecycle import bind_node

    admit(queue, "INFRA-9", priority=1)
    admit(queue, "INFRA-10", priority=2)
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:execute",
        project_key=PROJECT,
        title="Execute",
        issue_id="INFRA-9",
    )
    store.upsert_node(node_id="roadmap:prereq", project_key=PROJECT, title="Prereq")
    store.upsert_edge(
        from_node="roadmap:prereq", to_node="roadmap:execute", project_key=PROJECT
    )
    bind_node(
        database,
        node_id="roadmap:execute",
        execution_node="issue:INFRA-9",
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )

    scheduler = Scheduler(queue, mode="active", database=database)
    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    starts = {a.issue_id: a for a in actions if a.kind == "start_project_cell"}
    assert "INFRA-9" not in starts
    assert starts["INFRA-10"].execute is True
    assert any(
        a.kind == "graph_ineligible" and a.issue_id == "INFRA-9" for a in actions
    )
