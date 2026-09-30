"""INFRA-565: every finished task in the live dashboard snapshot carries
``completed_at``, the time it merged or settled.

Seeds a migrated database with a project graph at scale (a few hundred
done roadmap nodes with real distinct ids and completion stamps, a
fifth of them edgeless, plus admitted issues with and without a merged
review and an accepted packet) and reads it through the production path:
``DatabaseProjectionSource`` -> ``ProjectionViewService.snapshot`` ->
``live_dashboard_snapshot`` (what ``/dashboard/snapshot.json`` serves).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from hermes_orchestrator import explain
from hermes_orchestrator.db import Database
from hermes_orchestrator.remote import views
from hermes_orchestrator.remote.console import live_dashboard_snapshot
from hermes_orchestrator.remote.views import (
    DatabaseProjectionSource,
    ProjectionViewService,
)
from tests import task_evidence_fixtures as fx

DONE_ROADMAP = 300


def roadmap_done_at(index: int) -> str:
    return fx.at(index * 37)


def _roadmap(
    db: Database, slug: str, *, state: str, updated_at: str, issue_id=None
) -> None:
    fx.insert(
        db,
        "work_nodes",
        node_id=f"roadmap:{slug}",
        schema_version=1,
        project_key=fx.PROJECT,
        kind="roadmap",
        issue_id=issue_id,
        title=f"Roadmap {slug}",
        state=state,
        created_at=fx.at(0),
        updated_at=updated_at,
    )


def _edge(db: Database, source: str, target: str) -> None:
    fx.insert(
        db,
        "work_edges",
        from_node=source,
        to_node=target,
        project_key=fx.PROJECT,
        kind="prerequisite",
        created_at=fx.at(0),
    )


def _issue(db: Database, issue_id: str, *, state: str, updated_at: str) -> None:
    fx.insert(
        db,
        "admitted_issues",
        issue_id=issue_id,
        project_key=fx.PROJECT,
        priority=2,
        state=state,
        instruction_id=f"instr-{issue_id}",
        admitted_at=fx.at(0),
        updated_at=updated_at,
    )


def _packet(db: Database, packet_id: str, issue_id: str, *, state: str, at: str):
    fx.insert(
        db,
        "subagent_packets",
        packet_id=packet_id,
        issue_id=issue_id,
        project_key=fx.PROJECT,
        cell_id=fx.CELL,
        session_id=fx.SESSION,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files_json=json.dumps(["src/a.py"]),
        worktree=f"/tmp/lane-{packet_id}",
        depends_on_json="[]",
        red_test="test_x",
        verification_json="[]",
        invariants="inv",
        resource_note="note",
        state=state,
        created_at=fx.at(0),
        updated_at=at,
    )


# The merged issue's review settles well after its admission row moved.
MERGED_REVIEW_MINUTE = 20_000


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database.open(tmp_path / "state.db")
    fx.package(db)
    fx.cell(db)
    for index in range(DONE_ROADMAP):
        _roadmap(db, f"rd-{index}", state="done", updated_at=roadmap_done_at(index))
        # Chains of three; every fifth node has no edge at all.
        if index % 5 not in (0, 1):
            _edge(db, f"roadmap:rd-{index - 1}", f"roadmap:rd-{index}")
    _roadmap(db, "next-up", state="planned", updated_at=fx.at(9))
    _edge(db, "roadmap:rd-299", "roadmap:next-up")
    _roadmap(db, "in-flight", state="running", updated_at=fx.at(9))

    # FXC-1 merged: its completion is the merged review's settlement.
    _issue(db, "FXC-1", state="done", updated_at=fx.at(30))
    fx.review(
        db,
        "FXC-1",
        "a" * 40,
        "evt-fxc-1",
        state="merged",
        number=41,
        merge_sha="b" * 40,
        minute=MERGED_REVIEW_MINUTE,
    )
    # FXC-2 done with no merged review: its admission's done transition.
    _issue(db, "FXC-2", state="done", updated_at=fx.at(40))
    fx.review(
        db,
        "FXC-2",
        "c" * 40,
        "evt-fxc-2",
        state="changes_requested",
        number=42,
        minute=35,
    )
    # FXC-3 still in development: not finished, no completion time.
    _issue(db, "FXC-3", state="in_development", updated_at=fx.at(50))
    _packet(db, "pk-accepted-1", "FXC-3", state="accepted", at=fx.at(55))
    _packet(db, "pk-reserved-2", "FXC-3", state="reserved", at=fx.at(56))
    yield db
    db.close()


def _snapshot(database: Database) -> dict:
    view = ProjectionViewService(
        DatabaseProjectionSource(
            database, slot_limit=lambda _key: 2, project_keys=lambda: (fx.PROJECT,)
        )
    ).snapshot(None)
    return live_dashboard_snapshot(view)


def _tasks(snapshot: dict) -> dict[str, dict]:
    (project,) = snapshot["projects"]
    return {task["task_id"]: task for task in project["tasks"]}


def test_every_done_task_carries_its_completion_time(database: Database) -> None:
    snapshot = _snapshot(database)
    (project,) = snapshot["projects"]
    assert not [u for u in project.get("unavailable") or () if "completion" in u]
    tasks = _tasks(snapshot)
    assert len(tasks) >= DONE_ROADMAP + 5

    edged = {e["from_task_id"] for e in project["edges"]} | {
        e["to_task_id"] for e in project["edges"]
    }
    edgeless = [
        f"roadmap:rd-{i}" for i in range(DONE_ROADMAP) if f"roadmap:rd-{i}" not in edged
    ]
    assert len(edgeless) == DONE_ROADMAP // 5
    for index in range(DONE_ROADMAP):
        task = tasks[f"roadmap:rd-{index}"]
        assert task["state"] == "done"
        assert task["completed_at"] == roadmap_done_at(index), index

    merged = tasks["issue:FXC-1"]
    assert merged["state"] == "done"
    assert merged["completed_at"] == fx.at(MERGED_REVIEW_MINUTE + 0.2)
    assert tasks["issue:FXC-2"]["completed_at"] == fx.at(40)
    assert tasks["packet:pk-accepted-1"]["state"] == "done"
    assert tasks["packet:pk-accepted-1"]["completed_at"] == fx.at(55)

    for unfinished in (
        "issue:FXC-3",
        "packet:pk-reserved-2",
        "roadmap:next-up",
        "roadmap:in-flight",
    ):
        assert tasks[unfinished]["state"] != "done"
        assert tasks[unfinished]["completed_at"] is None, unfinished


def test_the_board_merged_window_uses_the_same_completion_stamp(
    database: Database,
) -> None:
    """The board lists a done issue as merged when its completion stamp
    falls in the window; the snapshot's ``completed_at`` is that stamp."""

    tasks = _tasks(_snapshot(database))
    merged_at = fx.BASE + timedelta(minutes=MERGED_REVIEW_MINUTE + 0.2)
    with database.read_snapshot() as reader:
        inside = explain.build_board(
            reader, fx.PROJECT, now=merged_at + timedelta(hours=1), slot_limit=2
        )
        after = explain.build_board(
            reader, fx.PROJECT, now=merged_at + timedelta(hours=30), slot_limit=2
        )
    assert "FXC-1" in [entry.issue_id for entry in inside.sections["merged"]]
    assert "FXC-1" not in [entry.issue_id for entry in after.sections["merged"]]
    assert tasks["issue:FXC-1"]["completed_at"] == merged_at.isoformat()


def test_an_unreadable_completion_source_is_named_not_blank(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed completion read leaves every ``completed_at`` unknown and
    names the fact in the project's ``unavailable`` list; the graph itself
    still renders."""

    def unreadable(_reader, _project_key):
        raise sqlite3.OperationalError("database disk image is malformed")

    monkeypatch.setattr(views, "completion_times", unreadable)
    snapshot = _snapshot(database)
    (project,) = snapshot["projects"]
    assert any(
        u.startswith("completion_times_unavailable:")
        for u in project.get("unavailable") or ()
    ), project.get("unavailable")
    assert len(project["tasks"]) >= DONE_ROADMAP
    assert all(t["completed_at"] is None for t in project["tasks"])


def test_a_completion_read_failure_is_never_folded_into_plans_unavailable(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plans-read failure and a completion-times-read failure are two
    DIFFERENT facts, even on the same snapshot cut: each is reported under
    its OWN named fact through ``DatabaseProjectionSource``, and neither
    one hides or is folded into the other."""

    def unreadable_plans(_reader, _project_key):
        raise ValueError("plans corrupt")

    def unreadable_completions(_reader, _project_key):
        raise sqlite3.OperationalError("database disk image is malformed")

    monkeypatch.setattr(views, "read_project_plans", unreadable_plans)
    monkeypatch.setattr(views, "completion_times", unreadable_completions)
    snapshot = _snapshot(database)
    (project,) = snapshot["projects"]
    unavailable = project.get("unavailable") or ()
    assert any(u.startswith("plans_unavailable:") for u in unavailable), unavailable
    assert any(
        u.startswith("completion_times_unavailable:") for u in unavailable
    ), unavailable
    # Neither fact absorbs the other: a completions failure is never
    # reported as a "plans" fact and vice versa.
    assert not any(
        u.startswith("plans_unavailable:") and "completion" in u for u in unavailable
    )
    assert len(project["tasks"]) >= DONE_ROADMAP
    assert all(t["completed_at"] is None for t in project["tasks"])
