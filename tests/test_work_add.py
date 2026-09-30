"""INFRA-546: ``work add`` through the CLI entry point, against a migrated
disposable state database and a scripted Linear transport."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.cli as cli_module
import hermes_orchestrator.task_linear_sync as sync_module
import hermes_orchestrator.work_add as work_add_module
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_work_graph import build_graph
from hermes_orchestrator.queue import QueueService
from tests.test_cli import base_arguments, invoke
from tests.test_task_edits import TEAM_ID, FakeLinear

PROJECT = "demo"
AFTER_ISSUE = "DEMO-41"
PARENT_ISSUE = "DEMO-42"
LEAD_CELL = "cell-demo-lead-7"
LEAD_SESSION = "session-demo-lead-7"
NOW = datetime(2026, 9, 25, 12, 0, tzinfo=UTC)


@pytest.fixture
def repo(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> tuple[tuple[Path, Path], FakeLinear]:
    repo_root, state_dir = configured_repo
    (repo_root / "config" / "linear.yaml").write_text(
        "assignee_ids: {operator: user-operator, ryan: user-ryan}\n"
        "teams:\n"
        "  ENG:\n"
        f"    team_id: {TEAM_ID}\n"
        "    status_ids:\n"
        "      Todo: state-todo\n"
        "      In Development: state-development\n"
        "      Review: state-review\n"
        "      Done: state-done\n",
        encoding="utf-8",
    )
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        queue = QueueService(database, EventStore(database), (PROJECT,))
        for issue, priority in ((AFTER_ISSUE, 2), (PARENT_ISSUE, 3)):
            queue.admit(
                AdmissionRequest(
                    issue_id=issue,
                    project_key=PROJECT,
                    linear_priority=priority,
                    admitted_by="operator",
                    instruction_id=f"seed-{issue}",
                )
            )
    finally:
        database.close()

    linear = FakeLinear()

    class _Keychain:
        def read(self, service: str, account: str) -> str:
            return "linear-test-token"

    monkeypatch.setattr(cli_module, "Keychain", _Keychain)
    monkeypatch.setattr(sync_module, "LinearGraphQLTransport", lambda token: linear)
    return configured_repo, linear


def _seed_lead(state_dir: Path) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, created_at, updated_at) "
                "VALUES (?, ?, 'active', 'max-c', ?, ?, ?)",
                (LEAD_CELL, PROJECT, LEAD_SESSION, NOW.isoformat(), NOW.isoformat()),
            )
    finally:
        database.close()


def _work_add(configured: tuple[Path, Path], *extra: str) -> Any:
    return invoke(
        [
            *base_arguments(configured),
            "work",
            "add",
            "--title",
            "Ship the widget",
            "--project",
            PROJECT,
            "--priority",
            "2",
            "--description",
            "Build and ship it.",
            "--json",
            *extra,
        ]
    )


def _dump(state_dir: Path) -> list[str]:
    connection = sqlite3.connect(state_dir / "state.db")
    try:
        return list(connection.iterdump())
    finally:
        connection.close()


def _creates(linear: FakeLinear) -> int:
    return sum(1 for operation, _ in linear.calls if operation == "IssueCreate")


def _rows(state_dir: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    connection = sqlite3.connect(state_dir / "state.db")
    connection.row_factory = sqlite3.Row
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def test_work_add_creates_admits_links_and_notifies(repo) -> None:
    configured, linear = repo
    _, state_dir = configured
    _seed_lead(state_dir)

    result = _work_add(
        configured, "--after", AFTER_ISSUE, "--parent", PARENT_ISSUE, "--key", "w1"
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    node_id = payload["node_id"]
    issue_id = payload["issue_id"]
    assert payload["key"] == "w1"
    assert payload["replayed"] is False
    assert payload["admission"] == "admitted"
    assert issue_id not in (AFTER_ISSUE, PARENT_ISSUE)
    assert payload["edges"] == {
        "after": f"issue:{AFTER_ISSUE}",
        "parent": f"issue:{PARENT_ISSUE}",
    }
    # exactly one Linear issue, sent the task's title and description
    assert _creates(linear) == 1
    created = linear.issues[issue_id]
    assert created["title"] == "Ship the widget"
    assert created["description"] == "Build and ship it."
    assert created["team"] == TEAM_ID
    assert payload["linear_id"] == created["id"]
    # the node, linked to the issue
    (node,) = _rows(state_dir, "SELECT * FROM work_nodes WHERE node_id = ?", (node_id,))
    assert node["issue_id"] == issue_id
    assert node["project_key"] == PROJECT
    # the admission, under the key's instruction id
    (admitted,) = _rows(
        state_dir, "SELECT * FROM admitted_issues WHERE issue_id = ?", (issue_id,)
    )
    assert admitted["instruction_id"] == "work-add:w1"
    assert admitted["project_key"] == PROJECT
    assert admitted["priority"] == 2
    # the binding, node -> issue
    (binding,) = _rows(
        state_dir, "SELECT * FROM work_node_bindings WHERE node_id = ?", (node_id,)
    )
    assert binding["execution_node"] == f"issue:{issue_id}"
    # the edges: prerequisite after -> node, parent node -> parent
    edges = {
        (row["from_node"], row["to_node"], row["kind"])
        for row in _rows(
            state_dir,
            "SELECT from_node, to_node, kind FROM work_edges "
            "WHERE from_node = ? OR to_node = ?",
            (node_id, node_id),
        )
    }
    assert edges == {
        (f"issue:{AFTER_ISSUE}", node_id, "prerequisite"),
        (node_id, f"issue:{PARENT_ISSUE}", "parent"),
    }
    # the lead instruction, addressed to the live lead
    (packet,) = _rows(
        state_dir,
        "SELECT * FROM control_operations WHERE dedup_key = ?",
        (f"work-add:w1:{LEAD_CELL}",),
    )
    assert payload["notify"] == {"status": "queued", "packet": packet["operation_id"]}
    assert packet["kind"] == "coordinator.instruction"
    assert packet["session_id"] == LEAD_SESSION
    assert issue_id in json.loads(packet["result_json"])["text"]
    # dispatch waits on the --after prerequisite: the bound roadmap node
    # carries the edge and represents the issue's execution
    database = Database.open(state_dir / "state.db")
    try:
        graph = build_graph(database, PROJECT, now=NOW, slot_limit=4)
    finally:
        database.close()
    nodes = {node.node_id: node for node in graph.nodes}
    assert nodes[node_id].dependency_ready is False
    assert nodes[node_id].parked_reason == f"waiting on issue:{AFTER_ISSUE}"
    assert nodes[node_id].parent_node_id == f"issue:{PARENT_ISSUE}"
    assert nodes[f"issue:{issue_id}"].dispatch_eligible is False


def test_work_add_sends_the_priority_in_the_issue_create_input(repo) -> None:
    """INFRA-546 correction db8ffa36: ``--priority 2`` reaches Linear --
    the IssueCreate input the transport receives carries ``priority``."""

    configured, linear = repo
    _seed_lead(configured[1])

    result = _work_add(configured, "--key", "prio")

    assert result.exit_code == 0, result.output
    (create,) = [
        variables for operation, variables in linear.calls
        if operation == "IssueCreate"
    ]
    assert create["input"]["priority"] == 2


def test_after_resolves_an_unadmitted_issue_through_its_work_node(repo) -> None:
    """INFRA-546 correction db8ffa36: a bare ``--after`` id that is not an
    admitted issue resolves through ``work_nodes.issue_id`` in the same
    project, so the prerequisite edge starts at that roadmap node."""

    configured, _ = repo
    _, state_dir = configured
    _seed_lead(state_dir)
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_nodes(node_id, schema_version, project_key, "
                "kind, issue_id, title, deliverable, authorized, optional, "
                "state, owner_role, claims_json, parked_reason, created_at, "
                "updated_at) VALUES ('roadmap:demo-50', 1, ?, 'roadmap', "
                "'DEMO-50', 'Roadmap fifty', NULL, 1, 0, 'planned', NULL, "
                "'[]', NULL, ?, ?)",
                (PROJECT, NOW.isoformat(), NOW.isoformat()),
            )
    finally:
        database.close()

    result = _work_add(configured, "--after", "DEMO-50", "--key", "after50")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    node_id = payload["node_id"]
    assert payload["edges"]["after"] == "roadmap:demo-50"
    edges = {
        (row["from_node"], row["to_node"], row["kind"])
        for row in _rows(
            state_dir,
            "SELECT from_node, to_node, kind FROM work_edges WHERE to_node = ?",
            (node_id,),
        )
    }
    assert edges == {("roadmap:demo-50", node_id, "prerequisite")}


def _seed_roadmap_node(state_dir: Path, node_id: str, issue_id: str) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_nodes(node_id, schema_version, project_key, "
                "kind, issue_id, title, deliverable, authorized, optional, "
                "state, owner_role, claims_json, parked_reason, created_at, "
                "updated_at) VALUES (?, 1, ?, 'roadmap', ?, 'Roadmap node', "
                "NULL, 1, 0, 'planned', NULL, '[]', NULL, ?, ?)",
                (node_id, PROJECT, issue_id, NOW.isoformat(), NOW.isoformat()),
            )
    finally:
        database.close()


def _admit(state_dir: Path, issue_id: str) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        queue = QueueService(database, EventStore(database), (PROJECT,))
        queue.admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key=PROJECT,
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"seed-{issue_id}",
            )
        )
    finally:
        database.close()


def test_a_replay_after_the_after_issue_is_admitted_resolves_the_same(repo) -> None:
    """Critic finding on INFRA-546 correction db8ffa36: ``_reference``
    resolved a bare ``--after`` id to ``roadmap:<node>`` while the issue
    was unadmitted and to ``issue:<id>`` once it was admitted. Since the
    task-edit request id (``wa-<key>-after``) is fixed by ``--key``, the
    second run sent a changed body under the same id and TaskEditService
    refused it as ``request_id_reused`` -- the key was then permanently
    dead. Resolution must not depend on admission timing."""

    configured, _ = repo
    _, state_dir = configured
    _seed_lead(state_dir)
    _seed_roadmap_node(state_dir, "roadmap:demo-50", "DEMO-50")

    first = _work_add(configured, "--after", "DEMO-50", "--key", "k50")
    assert first.exit_code == 0, first.output
    assert json.loads(first.stdout)["edges"]["after"] == "roadmap:demo-50"

    _admit(state_dir, "DEMO-50")
    edges_before = _rows(
        state_dir,
        "SELECT from_node, to_node, kind FROM work_edges WHERE from_node = ?",
        ("roadmap:demo-50",),
    )

    again = _work_add(configured, "--after", "DEMO-50", "--key", "k50")

    assert again.exit_code == 0, again.output
    payload = json.loads(again.stdout)
    assert payload["replayed"] is True
    assert payload["edges"]["after"] == "roadmap:demo-50"
    edges_after = _rows(
        state_dir,
        "SELECT from_node, to_node, kind FROM work_edges WHERE from_node = ?",
        ("roadmap:demo-50",),
    )
    assert edges_after == edges_before


def test_a_replay_after_the_parent_issue_is_admitted_resolves_the_same(repo) -> None:
    """The same critic finding, for ``--parent``."""

    configured, _ = repo
    _, state_dir = configured
    _seed_lead(state_dir)
    _seed_roadmap_node(state_dir, "roadmap:demo-51", "DEMO-51")

    first = _work_add(configured, "--parent", "DEMO-51", "--key", "k51")
    assert first.exit_code == 0, first.output
    assert json.loads(first.stdout)["edges"]["parent"] == "roadmap:demo-51"

    _admit(state_dir, "DEMO-51")
    edges_before = _rows(
        state_dir,
        "SELECT from_node, to_node, kind FROM work_edges WHERE to_node = ?",
        ("roadmap:demo-51",),
    )

    again = _work_add(configured, "--parent", "DEMO-51", "--key", "k51")

    assert again.exit_code == 0, again.output
    payload = json.loads(again.stdout)
    assert payload["replayed"] is True
    assert payload["edges"]["parent"] == "roadmap:demo-51"
    edges_after = _rows(
        state_dir,
        "SELECT from_node, to_node, kind FROM work_edges WHERE to_node = ?",
        ("roadmap:demo-51",),
    )
    assert edges_after == edges_before


def test_a_replay_after_the_lead_cell_is_replaced_notifies_the_new_cell(
    repo,
) -> None:
    """INFRA-546 correction db8ffa36: the notice dedup key and packet id
    carry the lead cell id, so a replay after the project's lead cell was
    replaced queues the notice to the NEW cell instead of reporting the
    retired cell's packet as already queued."""

    configured, linear = repo
    _, state_dir = configured
    _seed_lead(state_dir)
    first = _work_add(configured, "--key", "rotate")
    assert first.exit_code == 0, first.output
    old_packet = json.loads(first.stdout)["notify"]["packet"]

    new_cell, new_session = "cell-demo-lead-8", "session-demo-lead-8"
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET state = 'failed' WHERE cell_id = ?",
                (LEAD_CELL,),
            )
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, created_at, updated_at) "
                "VALUES (?, ?, 'active', 'max-c', ?, ?, ?)",
                (new_cell, PROJECT, new_session, NOW.isoformat(), NOW.isoformat()),
            )
    finally:
        database.close()

    again = _work_add(configured, "--key", "rotate")

    assert again.exit_code == 0, again.output
    replay = json.loads(again.stdout)
    assert replay["replayed"] is True
    assert replay["notify"]["status"] == "queued"
    assert replay["notify"]["packet"] != old_packet
    (packet,) = _rows(
        state_dir,
        "SELECT * FROM control_operations WHERE dedup_key = ?",
        (f"work-add:rotate:{new_cell}",),
    )
    assert packet["operation_id"] == replay["notify"]["packet"]
    assert packet["cell_id"] == new_cell
    assert packet["session_id"] == new_session
    assert _creates(linear) == 1


def test_replaying_the_same_input_writes_nothing_and_creates_no_issue(repo) -> None:
    configured, linear = repo
    _, state_dir = configured
    _seed_lead(state_dir)
    first = _work_add(configured, "--after", AFTER_ISSUE)
    assert first.exit_code == 0, first.output
    before = _dump(state_dir)
    creates = _creates(linear)

    again = _work_add(configured, "--after", AFTER_ISSUE)

    assert again.exit_code == 0, again.output
    replay = json.loads(again.stdout)
    original = json.loads(first.stdout)
    assert replay["replayed"] is True
    assert replay["key"] == original["key"]  # derived from the input
    assert replay["issue_id"] == original["issue_id"]
    assert replay["admission"] == "replayed"
    assert replay["notify"] == {
        "status": "already_queued",
        "packet": original["notify"]["packet"],
    }
    assert _creates(linear) == creates == 1
    assert _dump(state_dir) == before


def test_a_crash_after_the_linear_create_converges_without_a_duplicate(
    repo,
) -> None:
    configured, linear = repo
    _, state_dir = configured
    linear.lose_create_response = True  # Linear creates it; we never hear

    first = _work_add(configured, "--key", "crash1")

    assert first.exit_code == 1, first.output
    refused = json.loads(first.stdout)
    assert refused["refused"] == "work_add_linear_pending"
    assert refused["refusal"]["clear"].startswith("retry after ")
    assert len(linear.issues) == 3  # the two fixtures plus the lost create
    assert (
        _rows(
            state_dir,
            "SELECT 1 FROM admitted_issues WHERE instruction_id = ?",
            ("work-add:crash1",),
        )
        == []
    )

    again = _work_add(configured, "--key", "crash1")

    assert again.exit_code == 0, again.output
    payload = json.loads(again.stdout)
    assert len(linear.issues) == 3  # adopted, not created twice
    (created,) = [key for key in linear.issues if key not in ("INFRA-1", "OTHER-1")]
    assert payload["issue_id"] == created
    assert payload["admission"] == "admitted"
    assert payload["notify"] == {"status": "no_live_lead", "packet": None}


def test_a_crash_between_linear_and_admission_converges_on_replay(
    repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured, linear = repo
    _, state_dir = configured
    _seed_lead(state_dir)

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt("process killed")

    with monkeypatch.context() as patch:
        patch.setattr(work_add_module, "admit_bound_in", crash)
        with pytest.raises(KeyboardInterrupt):
            _work_add(configured, "--key", "crash2", "--parent", PARENT_ISSUE)
    assert _creates(linear) == 1
    assert _rows(state_dir, "SELECT 1 FROM control_operations") == []

    again = _work_add(configured, "--key", "crash2", "--parent", PARENT_ISSUE)

    assert again.exit_code == 0, again.output
    payload = json.loads(again.stdout)
    assert _creates(linear) == 1
    assert payload["admission"] == "admitted"
    assert payload["notify"]["status"] == "queued"
    assert payload["edges"]["parent"] == f"issue:{PARENT_ISSUE}"


def test_a_key_reused_for_different_input_refuses_with_zero_writes(repo) -> None:
    configured, linear = repo
    _, state_dir = configured
    assert _work_add(configured, "--key", "same").exit_code == 0
    before = _dump(state_dir)

    result = _work_add(configured, "--key", "same", "--after", AFTER_ISSUE)

    assert result.exit_code == 1
    assert json.loads(result.stdout)["refused"] == "work_add_key_reused"
    assert _dump(state_dir) == before
    assert _creates(linear) == 1


def test_an_unknown_project_refuses_with_zero_writes(repo) -> None:
    configured, linear = repo
    _, state_dir = configured
    before = _dump(state_dir)

    result = invoke(
        [
            *base_arguments(configured),
            "work",
            "add",
            "--title",
            "Nowhere",
            "--project",
            "nosuch",
            "--priority",
            "2",
            "--json",
        ]
    )

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["refused"] == "work_add_unknown_project"
    assert payload["refusal"]["code"] == "work_add_unknown_project"
    assert _dump(state_dir) == before
    assert linear.calls == []


def test_an_unknown_after_reference_refuses_with_zero_writes(repo) -> None:
    configured, linear = repo
    _, state_dir = configured
    before = _dump(state_dir)

    result = _work_add(configured, "--after", "DEMO-99")

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["refused"] == "work_add_unknown_reference"
    assert "graph show --project demo" in payload["refusal"]["clear"]
    assert _dump(state_dir) == before
    assert linear.calls == []


def test_no_linear_routing_refuses_with_zero_writes(repo) -> None:
    configured, linear = repo
    repo_root, state_dir = configured
    # Settings refuse a project whose team linear.yaml does not route,
    # so the reachable case is a runtime with no Linear routing at all.
    (repo_root / "config" / "linear.yaml").unlink()
    before = _dump(state_dir)

    result = _work_add(configured)

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["refused"] == "work_add_no_linear_team"
    assert _dump(state_dir) == before
    assert linear.calls == []


def test_an_admission_that_lands_first_is_kept_and_only_bound(
    repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Competing mutation: another path (the graph's auto-admission)
    admits the new issue between the Linear link and ``work add``'s own
    admission. The existing admission is kept; the node is bound to it."""

    configured, linear = repo
    _, state_dir = configured
    original = work_add_module.WorkAdd._linear

    async def linked_then_admitted(self, key, project, node_id):
        issue_id, linear_id = await original(self, key, project, node_id)
        QueueService(self._database, EventStore(self._database), (PROJECT,)).admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key=PROJECT,
                linear_priority=4,
                admitted_by="operator",
                instruction_id=f"graph-auto-admit:{issue_id}",
            )
        )
        return issue_id, linear_id

    monkeypatch.setattr(work_add_module.WorkAdd, "_linear", linked_then_admitted)

    result = _work_add(configured, "--key", "race1")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["admission"] == "existing"
    (admitted,) = _rows(
        state_dir,
        "SELECT * FROM admitted_issues WHERE issue_id = ?",
        (payload["issue_id"],),
    )
    assert admitted["instruction_id"] == f"graph-auto-admit:{payload['issue_id']}"
    (binding,) = _rows(
        state_dir,
        "SELECT * FROM work_node_bindings WHERE node_id = ?",
        (payload["node_id"],),
    )
    assert binding["execution_node"] == f"issue:{payload['issue_id']}"
    assert _creates(linear) == 1


# -- INFRA-546 review corrections ---------------------------------------------


def test_a_rejected_create_is_retried_for_the_same_node_under_the_same_key(
    repo,
) -> None:
    """S7: Linear rejects the create -> ``work_add_linear_rejected``.
    Re-running the SAME command journals a fresh create for the SAME node
    (``wa-<key>-linear-2``) and converges; no second node is made."""

    configured, linear = repo
    _, state_dir = configured
    linear.reject_create = True

    first = _work_add(configured, "--key", "rej1")

    assert first.exit_code == 1, first.output
    refused = json.loads(first.stdout)
    assert refused["refused"] == "work_add_linear_rejected"
    assert "same key journals a fresh Linear create" in refused["refusal"]["clear"]
    nodes_before = _rows(state_dir, "SELECT node_id FROM work_nodes")

    linear.reject_create = False
    again = _work_add(configured, "--key", "rej1")

    assert again.exit_code == 0, again.output
    payload = json.loads(again.stdout)
    assert payload["admission"] == "admitted"
    assert payload["issue_id"] in linear.issues
    assert _rows(state_dir, "SELECT node_id FROM work_nodes") == nodes_before
    effects = _rows(
        state_dir,
        "SELECT state FROM external_effects WHERE target = ? "
        "ORDER BY created_at, rowid",
        (payload["node_id"],),
    )
    assert effects[0]["state"] == "failed"
    assert len(effects) == 2
    (linked,) = _rows(
        state_dir,
        "SELECT issue_id FROM work_nodes WHERE node_id = ?",
        (payload["node_id"],),
    )
    assert linked["issue_id"] == payload["issue_id"]


def test_a_default_key_replay_of_finished_work_refuses(repo) -> None:
    """S8: without ``--key`` the key is an input digest. Once the issue it
    added is done, the same input refuses ``work_add_replay_terminal``
    (clear: re-run with an explicit --key), naming the issue and its
    state, and writes nothing. A replay while it is still open is an
    ordinary replay carrying ``issue_state``."""

    configured, linear = repo
    _, state_dir = configured
    first = _work_add(configured)
    assert first.exit_code == 0, first.output
    issue_id = json.loads(first.stdout)["issue_id"]
    assert json.loads(first.stdout)["issue_state"] == "queued"

    open_replay = _work_add(configured)
    assert open_replay.exit_code == 0, open_replay.output
    body = json.loads(open_replay.stdout)
    assert body["replayed"] is True
    assert body["issue_state"] == "queued"

    connection = sqlite3.connect(state_dir / "state.db")
    try:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
            (issue_id,),
        )
        connection.commit()
    finally:
        connection.close()
    before = _dump(state_dir)

    finished = _work_add(configured)

    assert finished.exit_code == 1, finished.output
    refused = json.loads(finished.stdout)
    assert refused["refused"] == "work_add_replay_terminal"
    assert refused["issue_id"] == issue_id
    assert refused["issue_state"] == "done"
    assert refused["refusal"]["clear"].endswith("re-run with an explicit --key")
    assert _dump(state_dir) == before
    assert _creates(linear) == 1

    # An explicit key is new work, not a replay.
    fresh = _work_add(configured, "--key", "again1")
    assert fresh.exit_code == 0, fresh.output
    assert json.loads(fresh.stdout)["issue_id"] != issue_id
