"""INFRA-560: ``live_dashboard_snapshot`` carries no inline evidence.

A task with no bound issue has no delivery evidence by construction, so
it is marked confirmed empty; an issue-bound task carries no evidence
placeholder at all -- ``/dashboard/tasks/{project}/{issue}`` (and its
JSON twin) own that read.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_work_graph import WorkGraphStore
from hermes_orchestrator.remote.console import live_dashboard_snapshot
from hermes_orchestrator.remote.views import (
    DatabaseProjectionSource,
    ProjectionViewService,
)
from tests import task_evidence_fixtures as fx


@pytest.fixture
def database(tmp_path: Path):
    db = Database.open(tmp_path / "state.db")
    fx.package(db)
    fx.cell(db)
    fx.full_trace(db, "FXD-1")
    WorkGraphStore(db, events=EventStore(db)).upsert_node(
        node_id="roadmap:plan-only", project_key=fx.PROJECT, title="Plan only"
    )
    yield db
    db.close()


def _view(database: Database):
    return ProjectionViewService(
        DatabaseProjectionSource(
            database, slot_limit=lambda _key: 2, project_keys=lambda: (fx.PROJECT,)
        )
    ).snapshot(None)


def _tasks(snapshot) -> dict[str, dict]:
    return {
        task["task_id"]: task
        for project in snapshot["projects"]
        for task in project["tasks"]
    }


def test_issue_bound_tasks_carry_no_evidence_placeholder(database) -> None:
    tasks = _tasks(live_dashboard_snapshot(_view(database)))

    delivered = tasks["issue:FXD-1"]
    assert delivered["issue_id"] == "FXD-1"
    for key in (
        "evidence",
        "evidence_available",
        "evidence_unavailable",
        "history",
        "history_available",
        "history_unavailable",
    ):
        assert key not in delivered, key


def test_a_task_with_no_issue_is_confirmed_empty(database) -> None:
    tasks = _tasks(live_dashboard_snapshot(_view(database)))

    plan_only = tasks["roadmap:plan-only"]
    assert plan_only["issue_id"] is None
    assert plan_only["evidence_available"] is True
    assert plan_only["evidence"] == []
    assert plan_only["evidence_unavailable"] is None
    assert plan_only["history_available"] is False
    assert plan_only["history"] == []
    assert "no issue bound" in plan_only["history_unavailable"]
