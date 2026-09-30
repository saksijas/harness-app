"""INFRA-336 (Linear comments fbc26722 / 086c84b6): admission and graph
binding commit together.

``queue-add`` alone followed later by ``work-graph bind`` leaves a window
in which a new issue is dispatchable without its graph prerequisites.
``graph_lifecycle.admit_bound_in`` composes ``QueueService.admit_in``,
the node's issue link and ``bind_node_in`` on one caller transaction, so
either everything commits or nothing does, and a repeat of the identical
operation neither duplicates nor overwrites an established binding.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import admit_bound_in, bind_node
from hermes_orchestrator.project_work_graph import WorkGraphStore, build_graph
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.scheduler import select_dispatch, selected_issue_ids
from tests.test_cli import base_arguments, invoke

PROJECT = "demo"
NOW = datetime(2026, 9, 15, 3, 0, tzinfo=UTC)
TABLES = ("admitted_issues", "work_nodes", "work_node_bindings", "events")


@pytest.fixture
def database(tmp_path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _queue(database: Database) -> QueueService:
    return QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={PROJECT},
        now=lambda: NOW,
    )


def _request(issue_id: str = "OLD-3148", instruction: str = "m4-admit") -> Any:
    return AdmissionRequest(
        issue_id=issue_id,
        project_key=PROJECT,
        linear_priority=1,
        admitted_by="operator",
        instruction_id=instruction,
    )


def _seed_nodes(database: Database, *, prerequisite_done: bool) -> WorkGraphStore:
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:m3-complete",
        project_key=PROJECT,
        title="M3 complete",
        state="done" if prerequisite_done else "planned",
    )
    store.upsert_node(
        node_id="roadmap:m4",
        project_key=PROJECT,
        title="M4",
        deliverable="M4 verification",
        claims=("resource:pr2-builder-postgres",),
    )
    store.upsert_edge(
        from_node="roadmap:m3-complete", to_node="roadmap:m4", project_key=PROJECT
    )
    return store


def _dump(database: Database) -> dict[str, Any]:
    return {
        table: [
            tuple(row)
            for row in database.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        ]
        for table in TABLES
    }


def _admit_bound(database: Database, **overrides: Any) -> tuple[Any, dict]:
    kwargs: dict[str, Any] = dict(
        queue=_queue(database),
        request=_request(),
        node_id="roadmap:m4",
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )
    kwargs.update(overrides)
    with database.transaction() as connection:
        return admit_bound_in(connection, **kwargs)


# --- 1. blocked prerequisite: admitted, never dispatchable -------------------


def test_bound_admission_with_blocked_prerequisite_is_never_dispatchable(
    database: Database,
) -> None:
    _seed_nodes(database, prerequisite_done=False)

    issue, binding = _admit_bound(database)

    assert issue.issue_id == "OLD-3148"
    assert binding["execution_node"] == "issue:OLD-3148"
    assert binding["revision"] == 1
    node = database.execute(
        "SELECT issue_id FROM work_nodes WHERE node_id='roadmap:m4'"
    ).fetchone()
    assert node["issue_id"] == "OLD-3148"
    # The very same durable snapshot every dispatch owner consults: the
    # issue is admitted but its bound alias waits on its prerequisite, so
    # no window ever exists in which the issue is graph-selected.
    graph = build_graph(database, PROJECT, now=NOW)
    selection = select_dispatch(graph)
    assert "OLD-3148" not in selected_issue_ids(graph, selection)
    alias = next(n for n in graph.nodes if n.node_id == "roadmap:m4")
    assert alias.dispatch_eligible is False
    assert "roadmap:m3-complete" in (alias.parked_reason or "")
    events = [
        str(row["event_type"])
        for row in database.execute(
            "SELECT event_type FROM events ORDER BY sequence"
        ).fetchall()
    ]
    assert events.count("issue.admitted") == 1
    assert events.count("work_graph.binding_changed") == 1


def test_bound_admission_becomes_dispatchable_once_the_prerequisite_is_done(
    database: Database,
) -> None:
    _seed_nodes(database, prerequisite_done=True)
    _admit_bound(database)
    graph = build_graph(database, PROJECT, now=NOW)
    assert "OLD-3148" in selected_issue_ids(graph, select_dispatch(graph))


# --- 2. injected failure: neither admission nor binding nor events -----------


def test_injected_binding_event_failure_rolls_back_the_admission(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_nodes(database, prerequisite_done=False)
    before = _dump(database)
    real_append = EventStore.append

    def failing(self, connection, event):
        if event.event_type == "work_graph.binding_changed":
            raise RuntimeError("simulated crash between admission and binding")
        return real_append(self, connection, event)

    monkeypatch.setattr(EventStore, "append", failing)
    with pytest.raises(RuntimeError, match="simulated crash"):
        _admit_bound(database)
    assert _dump(database) == before
    assert (
        database.execute(
            "SELECT 1 FROM admitted_issues WHERE issue_id='OLD-3148'"
        ).fetchone()
        is None
    )


def test_binding_refusal_rolls_back_the_admission(database: Database) -> None:
    _seed_nodes(database, prerequisite_done=False)
    before = _dump(database)
    with pytest.raises(ValueError, match="supported completion policies"):
        _admit_bound(database, completion={"kind": "bogus"})
    assert _dump(database) == before


def test_node_in_another_project_or_already_linked_refuses_everything(
    database: Database,
) -> None:
    _seed_nodes(database, prerequisite_done=False)
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:m4", project_key=PROJECT, title="M4", issue_id="OTHER-1"
    )
    before = _dump(database)
    with pytest.raises(ValueError, match="already linked"):
        _admit_bound(database)
    assert _dump(database) == before
    with pytest.raises(ValueError, match="not in project"):
        _admit_bound(database, node_id="roadmap:missing")
    assert _dump(database) == before


# --- 3. idempotent retry; never overwrite an established policy --------------


def test_identical_retry_is_idempotent_and_writes_nothing(database: Database) -> None:
    _seed_nodes(database, prerequisite_done=False)
    first_issue, first_binding = _admit_bound(database)
    after_first = _dump(database)

    second_issue, second_binding = _admit_bound(database)

    assert second_issue == first_issue
    assert second_binding == first_binding
    assert second_binding["revision"] == 1
    assert _dump(database) == after_first


def test_retry_with_a_different_policy_never_overwrites_the_established_one(
    database: Database,
) -> None:
    _seed_nodes(database, prerequisite_done=False)
    _admit_bound(database)
    database.execute(
        "INSERT INTO reviews (review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, created_at, "
        "updated_at) VALUES ('review-m4', ?, 'OLD-3148', 'wake-1', 'repo', "
        "'branch', 1, 'sha-m4', 'approved', ?, ?)",
        (PROJECT, NOW.isoformat(), NOW.isoformat()),
    )
    established = _dump(database)

    # Same instruction, but a different completion policy at a stale
    # expected revision: refused, and the established manual policy stays.
    with pytest.raises(ValueError, match="binding revision changed"):
        _admit_bound(
            database,
            completion={
                "kind": "review_merged",
                "review_id": "review-m4",
                "reviewed_sha": "sha-m4",
            },
        )
    assert _dump(database) == established

    # Explicitly renewing at the current revision is still the supported
    # standalone path for already-admitted work.
    renewed = bind_node(
        database,
        node_id="roadmap:m4",
        execution_node="issue:OLD-3148",
        completion={
            "kind": "review_merged",
            "review_id": "review-m4",
            "reviewed_sha": "sha-m4",
        },
        expected_revision=1,
        now=NOW,
    )
    assert renewed["revision"] == 2


def test_conflicting_instruction_reuse_rolls_back_before_binding(
    database: Database,
) -> None:
    _seed_nodes(database, prerequisite_done=False)
    _admit_bound(database)
    established = _dump(database)
    with pytest.raises(Exception, match=r"already used|already admitted"):
        _admit_bound(database, request=_request(issue_id="OLD-3149"))
    assert _dump(database) == established


# --- 4. the supported command -------------------------------------------------


def test_queue_add_roadmap_node_admits_and_binds_atomically_and_replays(
    configured_repo: tuple[Any, Any],
) -> None:
    _root, state_dir = configured_repo
    init = invoke([*base_arguments(configured_repo), "init", "--json"])
    assert init.exit_code == 0, init.stderr
    database = Database.open(state_dir / "state.db")
    try:
        _seed_nodes(database, prerequisite_done=False)
    finally:
        database.close()
    argv = [
        *base_arguments(configured_repo),
        "queue-add",
        "OLD-3148",
        "--project",
        PROJECT,
        "--priority",
        "1",
        "--operator-instruction",
        "m4-admit",
        "--roadmap-node",
        "roadmap:m4",
        "--json",
    ]
    result = invoke(argv)
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["issue_id"] == "OLD-3148"
    assert payload["binding"]["execution_node"] == "issue:OLD-3148"
    assert payload["binding"]["revision"] == 1

    database = Database.open(state_dir / "state.db")
    try:
        after_first = _dump(database)
        graph = build_graph(database, PROJECT, now=NOW)
        assert "OLD-3148" not in selected_issue_ids(graph, select_dispatch(graph))
    finally:
        database.close()

    replay = invoke(argv)
    assert replay.exit_code == 0, replay.stderr
    assert json.loads(replay.stdout)["binding"]["revision"] == 1
    database = Database.open(state_dir / "state.db")
    try:
        assert _dump(database) == after_first
    finally:
        database.close()

    # A refused combined admission (unknown node) leaves nothing behind.
    refused = invoke(
        [
            *base_arguments(configured_repo),
            "queue-add",
            "OLD-3149",
            "--project",
            PROJECT,
            "--priority",
            "1",
            "--operator-instruction",
            "m5a-admit",
            "--roadmap-node",
            "roadmap:missing",
            "--json",
        ]
    )
    assert refused.exit_code == 1
    database = Database.open(state_dir / "state.db")
    try:
        assert _dump(database) == after_first
    finally:
        database.close()
