"""INFRA-352: inline task and dependency edits with visible Linear sync.

Every mutation here is driven through the real production entry point:
the dashboard's JSON routes on the app ``create_operations_app`` builds
from the real ``build_console_dependencies`` wiring, reached as a local
(loopback) browser over ``httpx.ASGITransport``. The Linear drain is the
real ``TaskLinearSync`` over a scripted in-memory GraphQL transport; no
test talks to Linear.

Per docs/review-contract.md section 2, each changed operation is proved
for: normal success, duplicate/replay, stale input, competing mutation,
refusal with zero writes, the interrupted external action (crash between
the local commit and the Linear projection), and the follow-on state the
next operation expects.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import bind_node
from hermes_orchestrator.project_work_graph import WorkGraphStore, build_graph
from hermes_orchestrator.remote.api import create_operations_app
from hermes_orchestrator.remote.auth import RemoteCredentialService
from hermes_orchestrator.remote.serve import build_console_dependencies
from hermes_orchestrator.system_winddown import remaining_work
from hermes_orchestrator.task_edits import created_node_id
from hermes_orchestrator.task_linear_sync import TaskLinearSync
from tests.remote.test_auth import FakeKeychain

PROJECT = "demo"
OTHER_PROJECT = "other"
GITHUB_REPOS = {
    PROJECT: "acme/hermes-task-edit-demo",
    OTHER_PROJECT: "acme/hermes-task-edit-other",
}
BASE_URL = "http://127.0.0.1:8787"
NOW = datetime(2026, 9, 23, 12, 0, tzinfo=UTC)
TEAM_ID = "team-demo-0001"

# Tables a planning edit may write. Everything else -- attempts, claims,
# assignments, reviews, candidates, receipts -- must be byte-identical
# before and after any task edit.
# ``work_graph_repair`` is the event store's own O(1) journal watermark,
# advanced by every appended event (``EventStore.append``).
_PLAN_TABLES = {
    "work_nodes",
    "work_edges",
    "events",
    "external_effects",
    "work_graph_repair",
}


def _dump(database: Database, *, exclude: set[str] = frozenset()) -> dict[str, list]:
    tables = [
        str(row["name"])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    return {
        table: [tuple(row) for row in database.execute(f"SELECT * FROM {table}")]
        for table in tables
        if table not in exclude
    }


def _seed_issue(
    database: Database, issue_id: str, *, project_key: str = PROJECT
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, state, "
            "admitted_at, updated_at) VALUES (?, ?, 1, 'queued', ?, ?)",
            (issue_id, project_key, NOW.isoformat(), NOW.isoformat()),
        )


def _seed_node(
    database: Database,
    slug: str,
    *,
    title: str,
    project_key: str = PROJECT,
    issue_id: str | None = None,
    deliverable: str | None = None,
) -> str:
    node_id = f"roadmap:{slug}"
    WorkGraphStore(database, events=EventStore(database), now=lambda: NOW).upsert_node(
        node_id=node_id,
        project_key=project_key,
        title=title,
        issue_id=issue_id,
        deliverable=deliverable,
    )
    return node_id


class Harness:
    def __init__(self, database: Database, client: httpx.AsyncClient) -> None:
        self.database = database
        self.client = client
        self.csrf = ""

    async def post(self, path: str, body: dict[str, Any]) -> tuple[int, dict]:
        response = await self.client.post(
            path, json=body, headers={"x-csrf-token": self.csrf}
        )
        return response.status_code, response.json()

    async def create(self, **body: Any) -> tuple[int, dict]:
        body.setdefault("project_key", PROJECT)
        return await self.post("/dashboard/api/tasks", body)

    async def edit(self, node_id: str, revision: int, request_id: str, **changes: Any):
        return await self.post(
            "/dashboard/api/tasks/edit",
            {
                "request_id": request_id,
                "node_id": node_id,
                "expected_revision": revision,
                "changes": changes,
            },
        )

    async def dependency(
        self,
        node_id: str,
        revision: int,
        request_id: str,
        prerequisite: str,
        present=True,
    ):
        return await self.post(
            "/dashboard/api/tasks/dependency",
            {
                "request_id": request_id,
                "node_id": node_id,
                "expected_revision": revision,
                "prerequisite": prerequisite,
                "present": present,
            },
        )

    async def snapshot(self) -> dict:
        response = await self.client.get("/dashboard/snapshot.json")
        assert response.status_code == 200, response.text
        return response.json()

    def revision(self, node_id: str) -> int:
        return int(
            self.database.scalar(
                "SELECT plan_revision FROM work_nodes WHERE node_id = ?", (node_id,)
            )
        )


def _app(database: Database, state_dir: Path, **overrides: Any):
    store = FakeKeychain()
    RemoteCredentialService(keychain=store).initialize()
    dependencies = build_console_dependencies(
        database=database,
        github_repos=GITHUB_REPOS,
        secret_store=store,
        playbook_path=state_dir / "playbooks.yaml",
    )
    if overrides:
        dependencies = dataclasses.replace(dependencies, **overrides)
    return create_operations_app(dependencies)


async def _harness(database: Database, state_dir: Path, **overrides: Any) -> Harness:
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=_app(database, state_dir, **overrides),
            client=("127.0.0.1", 50123),
            raise_app_exceptions=False,
        ),
        base_url=BASE_URL,
    )
    harness = Harness(database, client)
    response = await client.get("/dashboard/api/csrf")
    assert response.status_code == 200
    harness.csrf = response.json()["csrf"]
    return harness


@pytest.fixture
def database(tmp_path: Path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest_asyncio.fixture
async def harness(database: Database, tmp_path: Path) -> AsyncIterator[Harness]:
    value = await _harness(database, tmp_path)
    try:
        yield value
    finally:
        await value.client.aclose()


def _task(snapshot: dict, node_id: str) -> dict:
    for project in snapshot["projects"]:
        for task in project["tasks"]:
            if node_id in task["aliases"]:
                return task
    raise AssertionError(f"{node_id} not in snapshot")


# -- create -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_commits_a_local_only_task_with_its_event(
    harness: Harness,
) -> None:
    status, body = await harness.create(
        request_id="create-0001-aaaa",
        title="Wire the editor",
        scope="Scope text",
        acceptance="Saves survive restart",
        priority=1,
        milestone="M1",
    )
    assert status == 200, body
    node_id = created_node_id("create-0001-aaaa")
    assert body["node_id"] == node_id
    assert body["replayed"] is False
    plan = body["plan"]
    assert plan["title"] == "Wire the editor"
    assert plan["scope"] == "Scope text"
    assert plan["acceptance"] == "Saves survive restart"
    assert plan["priority"] == 1
    assert plan["milestone"] == "M1"
    assert plan["linear"]["local_only"] is True
    assert plan["linear"]["link_state"] == "unlinked"
    receipt = harness.database.execute(
        "SELECT event_type, aggregate_id FROM events WHERE event_id = ?",
        ("task-edit:create-0001-aaaa",),
    ).fetchone()
    assert tuple(receipt) == ("task.edited", node_id)
    # No Linear obligation exists for a local-only task.
    assert harness.database.scalar("SELECT count(*) FROM external_effects") == 0

    snapshot = await harness.snapshot()
    task = _task(snapshot, node_id)
    assert task["plan"]["revision"] == body["revision"]
    assert task["plan"]["linear"]["local_only"] is True
    assert "M1" in snapshot["projects"][0]["milestones"]


@pytest.mark.asyncio
async def test_create_replay_after_a_lost_response_writes_nothing(
    harness: Harness,
) -> None:
    status, first = await harness.create(request_id="create-lost-0001", title="Once")
    assert status == 200
    before = _dump(harness.database)
    status, again = await harness.create(request_id="create-lost-0001", title="Once")
    assert status == 200
    assert again["replayed"] is True
    assert again["node_id"] == first["node_id"]
    assert again["revision"] == first["revision"]
    assert _dump(harness.database) == before
    assert harness.database.scalar("SELECT count(*) FROM work_nodes") == 1


@pytest.mark.asyncio
async def test_request_id_reused_for_a_different_request_refuses_with_zero_writes(
    harness: Harness,
) -> None:
    await harness.create(request_id="create-reuse-0001", title="First")
    before = _dump(harness.database)
    status, body = await harness.create(request_id="create-reuse-0001", title="Second")
    assert (status, body["code"]) == (409, "request_id_reused")
    assert _dump(harness.database) == before


@pytest.mark.asyncio
async def test_create_subtask_is_the_same_task_type_with_a_parent_edge(
    harness: Harness,
) -> None:
    parent = _seed_node(harness.database, "parent", title="Parent task")
    status, body = await harness.create(
        request_id="create-sub-0001", title="Child", parent=parent
    )
    assert status == 200, body
    child = body["node_id"]
    assert child.startswith("roadmap:")
    edges = harness.database.execute(
        "SELECT from_node, to_node, kind FROM work_edges ORDER BY kind"
    ).fetchall()
    assert [tuple(edge) for edge in edges] == [(child, parent, "parent")]
    task = _task(await harness.snapshot(), child)
    assert task["parent_task_id"] == parent
    assert task["prerequisites"] == []  # parentage is not a prerequisite


@pytest.mark.asyncio
async def test_create_with_an_unknown_parent_refuses_with_zero_writes(
    harness: Harness,
) -> None:
    _seed_node(harness.database, "elsewhere", title="Other", project_key=OTHER_PROJECT)
    before = _dump(harness.database)
    for parent in ("roadmap:missing", "roadmap:elsewhere", "issue:NOPE-1"):
        status, body = await harness.create(
            request_id=f"create-bad-{parent[-4:]}-01", title="Child", parent=parent
        )
        assert (status, body["code"]) == (409, "unknown_reference"), parent
    assert _dump(harness.database) == before


# -- edit -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_edit_commits_with_expected_revision_and_survives_restart(
    harness: Harness, tmp_path: Path
) -> None:
    node = _seed_node(harness.database, "plan", title="Old title", deliverable="old")
    revision = harness.revision(node)
    status, body = await harness.edit(
        node,
        revision,
        "edit-0001-aaaaa",
        title="New title",
        scope="line one\nline two",
        acceptance="done when x",
        priority=2,
    )
    assert status == 200, body
    assert body["revision"] == revision + 1
    assert body["plan"]["scope"] == "line one\nline two"
    edited = harness.database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'work_graph.node_plan_edited' AND aggregate_id = ?",
        (node,),
    ).fetchone()
    payload = json.loads(edited["payload_json"])
    assert payload["fields"] == ["acceptance", "deliverable", "plan_priority", "title"]
    assert payload["plan_revision"] == revision + 1

    # A daemon restart: a new process opens the same file and a new app
    # (new local session, new CSRF key scope) reads the acknowledged edit.
    database_path = tmp_path / "state.db"
    reopened = Database.open(database_path)
    try:
        restarted = await _harness(reopened, tmp_path / "restart")
        try:
            task = _task(await restarted.snapshot(), node)
            assert task["plan"]["title"] == "New title"
            assert task["plan"]["revision"] == revision + 1
        finally:
            await restarted.client.aclose()
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_stale_revision_refuses_with_current_plan_and_zero_writes(
    harness: Harness,
) -> None:
    node = _seed_node(harness.database, "stale", title="Base")
    revision = harness.revision(node)
    await harness.edit(node, revision, "edit-first-00001", title="Theirs")
    before = _dump(harness.database)
    status, body = await harness.edit(node, revision, "edit-stale-00001", title="Mine")
    assert (status, body["code"]) == (409, "stale_revision")
    assert body["current"]["title"] == "Theirs"
    assert body["current"]["revision"] == revision + 1
    assert _dump(harness.database) == before


@pytest.mark.asyncio
async def test_competing_editors_exactly_one_wins(
    harness: Harness, tmp_path: Path
) -> None:
    node = _seed_node(harness.database, "race", title="Base")
    revision = harness.revision(node)
    second = await _harness(harness.database, tmp_path / "second")
    try:
        first_status, _ = await harness.edit(
            node, revision, "race-a-000000001", title="A"
        )
        second_status, second_body = await second.edit(
            node, revision, "race-b-000000001", title="B"
        )
    finally:
        await second.client.aclose()
    assert first_status == 200
    assert (second_status, second_body["code"]) == (409, "stale_revision")
    assert (
        harness.database.scalar(
            "SELECT title FROM work_nodes WHERE node_id = ?", (node,)
        )
        == "A"
    )


@pytest.mark.asyncio
async def test_edit_replay_returns_the_stored_result_without_writing(
    harness: Harness,
) -> None:
    node = _seed_node(harness.database, "replay", title="Base")
    revision = harness.revision(node)
    status, first = await harness.edit(node, revision, "edit-replay-0001", title="X")
    assert status == 200
    before = _dump(harness.database)
    status, again = await harness.edit(node, revision, "edit-replay-0001", title="X")
    assert status == 200
    assert again["replayed"] is True
    assert again["revision"] == first["revision"]
    assert _dump(harness.database) == before


@pytest.mark.asyncio
async def test_invalid_fields_and_non_roadmap_tasks_refuse_with_zero_writes(
    harness: Harness,
) -> None:
    node = _seed_node(harness.database, "valid", title="Base")
    _seed_issue(harness.database, "INFRA-9")
    revision = harness.revision(node)
    before = _dump(harness.database)
    cases = [
        ({"title": "  "}, 400, "invalid_title"),
        ({"title": "a\nb"}, 400, "invalid_title"),
        ({"priority": 9}, 400, "invalid_priority"),
        ({"state": "done"}, 400, "invalid_changes"),
    ]
    for index, (changes, code_status, code) in enumerate(cases):
        status, body = await harness.edit(
            node, revision, f"edit-bad-{index:07d}", **changes
        )
        assert (status, body["code"]) == (code_status, code), changes
    status, body = await harness.edit("issue:INFRA-9", 1, "edit-issue-00001", title="X")
    assert (status, body["code"]) == (409, "task_not_editable")
    assert _dump(harness.database) == before


@pytest.mark.asyncio
async def test_unchanged_values_acknowledge_without_bumping_the_revision(
    harness: Harness,
) -> None:
    node = _seed_node(harness.database, "same", title="Same")
    revision = harness.revision(node)
    status, body = await harness.edit(node, revision, "edit-same-000001", title="Same")
    assert status == 200
    assert body["revision"] == revision
    assert harness.revision(node) == revision


# -- dependencies and parentage ---------------------------------------------


@pytest.mark.asyncio
async def test_dependency_add_remove_and_cycle_refusal(harness: Harness) -> None:
    a = _seed_node(harness.database, "a", title="A")
    b = _seed_node(harness.database, "b", title="B")
    c = _seed_node(harness.database, "c", title="C")
    status, body = await harness.dependency(
        b, harness.revision(b), "dep-ab-000000001", a
    )
    assert status == 200, body
    assert body["plan"]["prerequisites"] == [a]
    status, body = await harness.dependency(
        c, harness.revision(c), "dep-bc-000000001", b
    )
    assert status == 200
    graph = build_graph(harness.database, PROJECT, now=NOW, slot_limit=6)
    assert (a, b) in {(e.from_node, e.to_node) for e in graph.edges}

    before = _dump(harness.database)
    # c depends on b depends on a: a depending on c closes a cycle.
    status, body = await harness.dependency(
        a, harness.revision(a), "dep-ca-000000001", c
    )
    assert (status, body["code"]) == (409, "dependency_cycle")
    status, body = await harness.dependency(
        a, harness.revision(a), "dep-aa-000000001", a
    )
    assert (status, body["code"]) == (409, "dependency_cycle")
    status, body = await harness.dependency(
        a, harness.revision(a), "dep-ax-000000001", "roadmap:ghost"
    )
    assert (status, body["code"]) == (409, "unknown_reference")
    status, body = await harness.dependency(
        a, harness.revision(a) - 1 or 99, "dep-stale-000001", b
    )
    assert (status, body["code"]) == (409, "stale_revision")
    assert _dump(harness.database) == before

    status, body = await harness.dependency(
        b, harness.revision(b), "dep-rm-000000001", a, present=False
    )
    assert status == 200
    assert body["plan"]["prerequisites"] == []


@pytest.mark.asyncio
async def test_dependency_cycle_through_a_bound_alias_is_refused(
    harness: Harness,
) -> None:
    _seed_issue(harness.database, "INFRA-7")
    alias = _seed_node(harness.database, "alias", title="Alias", issue_id="INFRA-7")
    bind_node(
        harness.database,
        node_id=alias,
        execution_node="issue:INFRA-7",
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )
    other = _seed_node(harness.database, "other", title="Other")
    # other depends on the issue itself; the alias depending on other would
    # be a cycle once the alias collapses onto the issue.
    WorkGraphStore(harness.database, events=EventStore(harness.database)).upsert_edge(
        from_node="issue:INFRA-7", to_node=other, project_key=PROJECT
    )
    before = _dump(harness.database)
    status, body = await harness.dependency(
        alias, harness.revision(alias), "dep-alias-000001", other
    )
    assert (status, body["code"]) == (409, "dependency_cycle")
    assert _dump(harness.database) == before


@pytest.mark.asyncio
async def test_parent_change_and_parent_cycle_refusal(harness: Harness) -> None:
    top = _seed_node(harness.database, "top", title="Top")
    mid = _seed_node(harness.database, "mid", title="Mid")
    status, _ = await harness.edit(
        mid, harness.revision(mid), "par-mid-00000001", parent=top
    )
    assert status == 200
    before = _dump(harness.database)
    status, body = await harness.edit(
        top, harness.revision(top), "par-top-00000001", parent=mid
    )
    assert (status, body["code"]) == (409, "parent_cycle")
    assert _dump(harness.database) == before
    # Parentage never creates a prerequisite.
    assert (
        harness.database.scalar(
            "SELECT count(*) FROM work_edges WHERE kind = 'prerequisite'"
        )
        == 0
    )
    status, body = await harness.edit(
        mid, harness.revision(mid), "par-clear-0000001", parent=None
    )
    assert status == 200
    assert body["plan"]["parent"] is None


# -- scope edits never rewrite execution history ------------------------------


@pytest.mark.asyncio
async def test_scope_edit_of_bound_task_invalidates_binding_but_not_history(
    harness: Harness,
) -> None:
    _seed_issue(harness.database, "INFRA-5")
    node = _seed_node(
        harness.database, "bound", title="Bound", issue_id="INFRA-5", deliverable="v1"
    )
    bind_node(
        harness.database,
        node_id=node,
        execution_node="issue:INFRA-5",
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )
    history_before = _dump(harness.database, exclude=_PLAN_TABLES)
    status, body = await harness.edit(
        node,
        harness.revision(node),
        "scope-bound-0001",
        scope="v2",
        acceptance="new acceptance",
    )
    assert status == 200, body
    # Every attempt/claim/assignment/review/binding row is untouched.
    assert _dump(harness.database, exclude=_PLAN_TABLES) == history_before
    graph = build_graph(harness.database, PROJECT, now=NOW, slot_limit=6)
    alias = next(n for n in graph.nodes if n.node_id == node)
    assert alias.parked_reason == "scope changed; explicit binding renewal required"
    task = _task(await harness.snapshot(), node)
    assert (
        task["readiness_reason"] == "scope changed; explicit binding renewal required"
    )
    # Linking/unlinking a bound task would move its scope identity.
    status, body = await harness.post(
        "/dashboard/api/tasks/linear-unlink",
        {
            "request_id": "unlink-bound-001",
            "node_id": node,
            "expected_revision": harness.revision(node),
        },
    )
    assert (status, body["code"]) == (409, "task_bound_to_execution")


def test_an_existing_binding_keeps_its_scope_hash_after_migration(
    database: Database,
) -> None:
    from hermes_orchestrator.graph_lifecycle import scope_hash

    _seed_issue(database, "INFRA-6")
    node = _seed_node(database, "hash", title="H", issue_id="INFRA-6", deliverable="d")
    row = database.execute(
        "SELECT * FROM work_nodes WHERE node_id = ?", (node,)
    ).fetchone()
    legacy = {
        k: row[k]
        for k in (
            "project_key",
            "issue_id",
            "deliverable",
            "authorized",
            "optional",
            "owner_role",
            "claims_json",
        )
    }
    import hashlib

    assert (
        scope_hash(row)
        == hashlib.sha256(json.dumps(legacy, sort_keys=True).encode()).hexdigest()
    )


# -- Linear link, sync and creation ---------------------------------------------


class FakeLinear:
    """A scripted Linear GraphQL transport: issues by identifier and by
    client UUID; optional failures injected per operation."""

    def __init__(self) -> None:
        self.issues: dict[str, dict[str, Any]] = {
            "INFRA-1": {
                "id": "uuid-infra-1",
                "team": TEAM_ID,
                "title": "L",
                "description": "Written in Linear",
            },
            "OTHER-1": {
                "id": "uuid-other-1",
                "team": "team-someone-else",
                "title": "Other team's issue",
                "description": "Theirs",
            },
        }
        self.calls: list[tuple[str, dict]] = []
        self.fail: dict[str, list[BaseException]] = {}
        self.lose_create_response = False
        self.reject_create = False
        self.create_gate: Any = None
        self.unreachable: set[str] = set()
        self.hang: Any = None

    def _issue_payload(self, key: str, issue: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": issue["id"],
            "identifier": key,
            "updatedAt": "2026-09-23T00:00:00Z",
            "state": {"id": "state-todo", "name": "Todo", "type": "unstarted"},
            "assignee": None,
            "team": {"id": issue["team"]},
        }

    async def execute(self, operation: str, query: str, variables: dict) -> dict:
        self.calls.append((operation, variables))
        failures = self.fail.get(operation)
        if failures:
            raise failures.pop(0)
        if self.hang is not None:
            await self.hang()
        if operation == "Issue" and variables["id"] in self.unreachable:
            raise httpx.ConnectError("unreachable")
        if operation == "Issue":
            key = variables["id"]
            if key not in self.issues:
                raise RuntimeError("Linear GraphQL operation failed")
            return {"issue": self._issue_payload(key, self.issues[key])}
        if operation == "IssueUpdate":
            for issue in self.issues.values():
                if issue["id"] == variables["id"]:
                    issue.update(variables["input"])
                    return {
                        "issueUpdate": {"success": True, "issue": {"id": issue["id"]}}
                    }
            raise RuntimeError("Linear GraphQL operation failed")
        if operation == "IssueCreate":
            data = variables["input"]
            if self.create_gate is not None:
                await self.create_gate()
            if self.reject_create:
                raise RuntimeError("Linear GraphQL operation failed")
            if any(issue["id"] == data["id"] for issue in self.issues.values()):
                raise RuntimeError("Linear GraphQL operation failed")
            key = f"INFRA-{100 + len(self.issues)}"
            self.issues[key] = {
                "id": data["id"],
                "team": data["teamId"],
                "title": data["title"],
                "description": data["description"],
            }
            if self.lose_create_response:
                self.lose_create_response = False
                raise httpx.ReadTimeout("response lost")
            return {
                "issueCreate": {
                    "success": True,
                    "issue": {"id": data["id"], "identifier": key},
                }
            }
        if operation == "IssueIdentity":
            for key, issue in self.issues.items():
                if issue["id"] == variables["id"]:
                    return {"issue": {"id": issue["id"], "identifier": key}}
            raise RuntimeError("Linear GraphQL operation failed")
        raise AssertionError(operation)


def _drain(database: Database, linear: FakeLinear) -> TaskLinearSync:
    return TaskLinearSync(
        database, transport=linear, team_id_for_project=lambda key: TEAM_ID
    )


@pytest_asyncio.fixture
async def linear_harness(
    database: Database, tmp_path: Path
) -> AsyncIterator[tuple[Harness, FakeLinear]]:
    linear = FakeLinear()
    value = await _harness(database, tmp_path, linear_sync=_drain(database, linear))
    try:
        yield value, linear
    finally:
        await value.client.aclose()


async def _link(harness: Harness, node: str, issue_id: str, request_id: str):
    return await harness.post(
        "/dashboard/api/tasks/linear-link",
        {
            "request_id": request_id,
            "node_id": node,
            "expected_revision": harness.revision(node),
            "issue_id": issue_id,
        },
    )


def _effects(database: Database) -> list[tuple]:
    return [
        tuple(row)
        for row in database.execute(
            "SELECT operation, state, target FROM external_effects ORDER BY rowid"
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_link_commits_with_its_pending_validation_and_the_drain_validates(
    linear_harness,
) -> None:
    harness, linear = linear_harness
    node = _seed_node(harness.database, "link", title="Link me")
    status, body = await _link(harness, node, "INFRA-1", "link-ok-00000001")
    assert status == 200, body
    assert body["plan"]["linear"]["link_state"] == "validating"
    assert body["plan"]["linear"]["local_only"] is False
    assert _effects(harness.database) == [("task_link", "pending", node)]

    status, body = await harness.post(
        "/dashboard/api/tasks/linear-sync", {"node_id": node}
    )
    assert status == 200
    assert [o["status"] for o in body["outcomes"]] == ["applied"]
    task = _task(await harness.snapshot(), node)
    assert task["plan"]["linear"]["link_state"] == "valid"
    # Replay of the drain: nothing pending, nothing sent.
    calls = len(linear.calls)
    status, body = await harness.post(
        "/dashboard/api/tasks/linear-sync", {"node_id": node}
    )
    assert body["outcomes"] == []
    assert len(linear.calls) == calls


@pytest.mark.asyncio
async def test_link_validation_failure_is_shown_and_invalid_input_refused(
    linear_harness,
) -> None:
    harness, _linear = linear_harness
    node = _seed_node(harness.database, "badlink", title="Bad link")
    before = _dump(harness.database)
    status, body = await _link(harness, node, "not an id", "link-bad-0000001")
    assert (status, body["code"]) == (400, "invalid_linear_issue_id")
    assert _dump(harness.database) == before

    status, body = await _link(harness, node, "INFRA-404", "link-404-0000001")
    assert status == 200
    await harness.post("/dashboard/api/tasks/linear-sync", {"node_id": node})
    linear_state = _task(await harness.snapshot(), node)["plan"]["linear"]
    assert linear_state["link_state"] == "invalid"
    assert linear_state["link"]["error"] == "issue_not_found"
    # The local link stays committed; the failure is displayed, not hidden.
    assert (
        harness.database.scalar(
            "SELECT issue_id FROM work_nodes WHERE node_id = ?", (node,)
        )
        == "INFRA-404"
    )


@pytest.mark.asyncio
async def test_linked_title_edit_journals_one_sync_and_a_newer_edit_supersedes_it(
    linear_harness,
) -> None:
    harness, linear = linear_harness
    node = _seed_node(harness.database, "sync", title="Sync")
    await _link(harness, node, "INFRA-1", "link-sync-000001")
    await harness.post("/dashboard/api/tasks/linear-sync", {"node_id": node})

    status, first = await harness.edit(
        node, harness.revision(node), "sync-edit-000001", title="T1"
    )
    assert status == 200
    assert first["plan"]["linear"]["sync"]["status"] == "pending"
    status, _second = await harness.edit(
        node, harness.revision(node), "sync-edit-000002", title="T2"
    )
    assert status == 200
    rows = harness.database.execute(
        "SELECT state, request_json, response_json FROM external_effects "
        "WHERE operation = 'task_sync' ORDER BY rowid"
    ).fetchall()
    assert [row["state"] for row in rows] == ["completed", "pending"]
    assert json.loads(rows[0]["response_json"])["retired"] is True
    assert json.loads(rows[1]["request_json"])["input"] == {"title": "T2"}

    # Interrupted external action: the first attempt fails in transport,
    # is recorded as retrying, and the retry applies exactly once.
    linear.fail["IssueUpdate"] = [httpx.ConnectError("offline")]
    status, body = await harness.post(
        "/dashboard/api/tasks/linear-sync", {"node_id": node}
    )
    assert [o["status"] for o in body["outcomes"]] == ["retrying"]
    sync = _task(await harness.snapshot(), node)["plan"]["linear"]["sync"]
    assert (sync["status"], sync["attempts"]) == ("retrying", 1)
    status, body = await harness.post(
        "/dashboard/api/tasks/linear-sync", {"node_id": node}
    )
    assert [o["status"] for o in body["outcomes"]] == ["applied"]
    assert linear.issues["INFRA-1"]["title"] == "T2"
    updates = [call for call in linear.calls if call[0] == "IssueUpdate"]
    assert len(updates) == 2  # one failed in transport, one applied
    assert all(set(call[1]["input"]) == {"title"} for call in updates)


@pytest.mark.asyncio
async def test_linked_issue_description_is_linear_owned(linear_harness) -> None:
    """F2: scope/acceptance edits of a task linked to an existing issue
    never overwrite that issue's description (INFRA-349: Linear owns it)."""

    harness, linear = linear_harness
    node = _seed_node(harness.database, "owned", title="Owned", deliverable="local")
    await _link(harness, node, "INFRA-1", "link-owned-00001")
    await harness.post("/dashboard/api/tasks/linear-sync", {"node_id": node})
    status, body = await harness.edit(
        node,
        harness.revision(node),
        "owned-edit-00001",
        scope="new local scope",
        acceptance="new acceptance",
    )
    assert status == 200
    assert body["plan"]["linear"]["sync"] is None
    assert (
        harness.database.scalar(
            "SELECT count(*) FROM external_effects WHERE operation = 'task_sync'"
        )
        == 0
    )
    await harness.edit(node, harness.revision(node), "owned-edit-00002", title="T")
    await harness.post("/dashboard/api/tasks/linear-sync", {"node_id": node})
    assert linear.issues["INFRA-1"]["description"] == "Written in Linear"
    assert linear.issues["INFRA-1"]["title"] == "T"


@pytest.mark.asyncio
async def test_other_team_link_never_receives_a_write(linear_harness) -> None:
    """F1: a link that failed validation is never written to."""

    harness, linear = linear_harness
    node = _seed_node(harness.database, "foreign", title="Foreign")
    await _link(harness, node, "OTHER-1", "link-other-00001")
    status, body = await harness.post(
        "/dashboard/api/tasks/linear-sync", {"node_id": node}
    )
    assert [(o["status"], o["error"]) for o in body["outcomes"]] == [
        ("failed", "issue_in_other_team")
    ]
    status, body = await harness.edit(
        node, harness.revision(node), "other-edit-00001", title="Mine"
    )
    assert status == 200
    assert body["plan"]["linear"]["link_state"] == "invalid"
    assert (
        harness.database.scalar(
            "SELECT count(*) FROM external_effects WHERE operation = 'task_sync'"
        )
        == 0
    )
    await harness.post("/dashboard/api/tasks/linear-sync", {"node_id": node})
    assert [c for c in linear.calls if c[0] == "IssueUpdate"] == []
    assert linear.issues["OTHER-1"]["title"] == "Other team's issue"


@pytest.mark.asyncio
async def test_sync_waits_while_its_link_validation_is_retrying(
    linear_harness,
) -> None:
    harness, linear = linear_harness
    node = _seed_node(harness.database, "waits", title="Waits")
    await _link(harness, node, "INFRA-1", "link-waits-00001")
    linear.fail["Issue"] = [httpx.ConnectError("down"), httpx.ConnectError("down")]
    await harness.post("/dashboard/api/tasks/linear-sync", {"node_id": node})
    await harness.edit(node, harness.revision(node), "waits-edit-00001", title="W2")
    _status, body = await harness.post(
        "/dashboard/api/tasks/linear-sync", {"node_id": node}
    )
    assert [(o["operation"], o["status"]) for o in body["outcomes"]] == [
        ("task_link", "retrying"),
        ("task_sync", "waiting"),
    ]
    assert [c for c in linear.calls if c[0] == "IssueUpdate"] == []
    _status, body = await harness.post(
        "/dashboard/api/tasks/linear-sync", {"node_id": node}
    )
    assert [(o["operation"], o["status"]) for o in body["outcomes"]] == [
        ("task_link", "applied"),
        ("task_sync", "applied"),
    ]
    assert linear.issues["INFRA-1"]["title"] == "W2"


async def _create_issue(harness: Harness, node: str, request_id: str):
    return await harness.post(
        "/dashboard/api/tasks/linear-create",
        {
            "request_id": request_id,
            "node_id": node,
            "expected_revision": harness.revision(node),
        },
    )


@pytest.mark.asyncio
async def test_a_rejected_create_fails_typed_and_a_new_request_retries(
    linear_harness,
) -> None:
    """F3: a GraphQL rejection with no issue under the id ends ``failed``
    (never retried forever); a new create request mints a new UUID v4."""

    harness, linear = linear_harness
    node = _seed_node(harness.database, "reject", title="Reject")
    status, _ = await _create_issue(harness, node, "reject-create-01")
    assert status == 200
    linear.reject_create = True
    status, body = await harness.post(
        "/dashboard/api/tasks/linear-sync", {"node_id": node}
    )
    assert [(o["status"], o["error"]) for o in body["outcomes"]] == [
        ("failed", "linear_rejected")
    ]
    plan = _task(await harness.snapshot(), node)["plan"]
    assert plan["linear"]["create"]["status"] == "failed"
    assert plan["linear"]["local_only"] is True

    linear.reject_create = False
    status, _ = await _create_issue(harness, node, "reject-create-02")
    assert status == 200
    uuids = [
        json.loads(row["request_json"])["issue_uuid"]
        for row in harness.database.execute(
            "SELECT request_json FROM external_effects "
            "WHERE operation = 'task_issue_create' ORDER BY rowid"
        ).fetchall()
    ]
    assert len(set(uuids)) == 2
    assert all(uuid.UUID(value).version == 4 for value in uuids)
    status, body = await harness.post(
        "/dashboard/api/tasks/linear-sync", {"node_id": node}
    )
    assert [o["status"] for o in body["outcomes"]] == ["applied"]


@pytest.mark.asyncio
async def test_an_edit_during_an_in_flight_create_follows_it_to_linear(
    linear_harness,
) -> None:
    """F4: the create sent the old title; the edit made while it was in
    flight is journaled as a sync with the link, so Linear converges."""

    import asyncio

    harness, linear = linear_harness
    node = _seed_node(harness.database, "inflight", title="Before")
    await _create_issue(harness, node, "inflight-create1")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gate() -> None:
        entered.set()
        await release.wait()

    linear.create_gate = gate
    drain = _drain(harness.database, linear)
    task = asyncio.create_task(drain.run(node))
    await entered.wait()
    status, _ = await harness.edit(
        node, harness.revision(node), "inflight-edit-01", title="After"
    )
    assert status == 200
    linear.create_gate = None
    release.set()
    assert [o.status for o in await task] == ["applied"]
    issue_id = harness.database.scalar(
        "SELECT issue_id FROM work_nodes WHERE node_id = ?", (node,)
    )
    assert linear.issues[issue_id]["title"] == "Before"
    assert [o.status for o in await drain.run(node)] == ["applied"]
    assert linear.issues[issue_id]["title"] == "After"


@pytest.mark.asyncio
async def test_recreate_after_unlink_is_a_new_issue_and_link_waits_for_create(
    linear_harness,
) -> None:
    """F5: a create after an unlink never re-arms the old effect or re-links
    the old issue; linking is refused while a create is in flight."""

    harness, _linear = linear_harness
    node = _seed_node(harness.database, "recreate", title="Recreate")
    await _create_issue(harness, node, "recreate-crt-001")
    status, body = await _link(harness, node, "INFRA-1", "recreate-link-01")
    assert (status, body["code"]) == (409, "linear_create_pending")
    await harness.post("/dashboard/api/tasks/linear-sync", {"node_id": node})
    first_issue = harness.database.scalar(
        "SELECT issue_id FROM work_nodes WHERE node_id = ?", (node,)
    )
    assert first_issue is not None
    status, _ = await harness.post(
        "/dashboard/api/tasks/linear-unlink",
        {
            "request_id": "recreate-unl-001",
            "node_id": node,
            "expected_revision": harness.revision(node),
        },
    )
    assert status == 200
    status, _ = await _create_issue(harness, node, "recreate-crt-002")
    assert status == 200
    await harness.post("/dashboard/api/tasks/linear-sync", {"node_id": node})
    second_issue = harness.database.scalar(
        "SELECT issue_id FROM work_nodes WHERE node_id = ?", (node,)
    )
    assert second_issue not in (None, first_issue)
    assert (
        harness.database.scalar(
            "SELECT count(DISTINCT effect_id) FROM external_effects "
            "WHERE operation = 'task_issue_create' AND target = ?",
            (node,),
        )
        == 2
    )


@pytest.mark.asyncio
async def test_the_daemon_maintenance_step_drains_pending_task_effects(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F6: the daemon's per-tick step drains owed effects with no browser
    open; the pending count is reported in system status, never as
    wind-down work."""

    from types import SimpleNamespace

    import hermes_orchestrator.cli as cli_module
    import hermes_orchestrator.task_linear_sync as sync_module
    from hermes_orchestrator.system_winddown import system_status
    from hermes_orchestrator.task_edits import TaskEditService
    from tests.test_cli import FakeService

    node = _seed_node(database, "daemon", title="Daemon")
    TaskEditService(database, project_keys=lambda: (PROJECT,)).link_linear(
        request_id="daemon-link-0001",
        node_id=node,
        expected_revision=int(
            database.scalar(
                "SELECT plan_revision FROM work_nodes WHERE node_id = ?", (node,)
            )
        ),
        issue_id="INFRA-1",
    )
    status = system_status(database._connection)
    assert status.task_linear_pending == 1
    assert status.as_dict()["task_linear_pending"] == 1
    assert not [i for i in status.remaining_now if i.kind == "external_effect"]

    linear = FakeLinear()

    class _Keychain:
        def read(self, service: str, account: str) -> str:
            return "linear-test-token"

    monkeypatch.setattr(cli_module, "Keychain", _Keychain)
    monkeypatch.setattr(sync_module, "LinearGraphQLTransport", lambda token: linear)
    settings = SimpleNamespace(
        linear=SimpleNamespace(teams={"ENG": SimpleNamespace(team_id=TEAM_ID)}),
        projects={PROJECT: SimpleNamespace(linear_team="ENG")},
    )
    tick = cli_module._task_linear_sync_tick(database, settings)
    assert tick is not None
    await cli_module._run_daemon(
        FakeService(),
        once=True,
        interval=60,
        database=database,
        task_linear_sync_tick=tick,
    )
    assert system_status(database._connection).task_linear_pending == 0
    assert _task_link_state(database, node) == "completed"
    assert (
        cli_module._task_linear_sync_tick(
            database, SimpleNamespace(linear=None, projects={})
        )
        is None
    )


def _task_link_state(database: Database, node: str) -> str:
    return str(
        database.scalar(
            "SELECT state FROM external_effects WHERE operation = 'task_link' "
            "AND target = ?",
            (node,),
        )
    )


@pytest.mark.asyncio
async def test_unlink_retires_pending_effects_and_never_writes_linear(
    linear_harness,
) -> None:
    harness, linear = linear_harness
    node = _seed_node(harness.database, "unlink", title="Unlink")
    await _link(harness, node, "INFRA-1", "link-unl-0000001")
    await harness.edit(node, harness.revision(node), "unl-edit-0000001", title="T")
    status, body = await harness.post(
        "/dashboard/api/tasks/linear-unlink",
        {
            "request_id": "unlink-000000001",
            "node_id": node,
            "expected_revision": harness.revision(node),
        },
    )
    assert status == 200, body
    assert body["plan"]["linear"]["local_only"] is True
    assert {state for _, state, _ in _effects(harness.database)} == {"completed"}
    await harness.post("/dashboard/api/tasks/linear-sync", {"node_id": node})
    assert linear.calls == []


@pytest.mark.asyncio
async def test_issue_create_after_a_lost_response_adopts_the_one_issue(
    linear_harness,
) -> None:
    harness, linear = linear_harness
    node = _seed_node(
        harness.database, "mkissue", title="Needs an issue", deliverable="Do x"
    )
    status, body = await harness.post(
        "/dashboard/api/tasks/linear-create",
        {
            "request_id": "mkissue-00000001",
            "node_id": node,
            "expected_revision": harness.revision(node),
        },
    )
    assert status == 200, body
    assert body["plan"]["linear"]["link_state"] == "creating"
    # A second create request while one is pending refuses (no double create).
    status, again = await harness.post(
        "/dashboard/api/tasks/linear-create",
        {
            "request_id": "mkissue-00000002",
            "node_id": node,
            "expected_revision": harness.revision(node),
        },
    )
    assert (status, again["code"]) == (409, "linear_create_pending")

    linear.lose_create_response = True
    status, body = await harness.post(
        "/dashboard/api/tasks/linear-sync", {"node_id": node}
    )
    assert [o["status"] for o in body["outcomes"]] == ["retrying"]
    assert (
        harness.database.scalar(
            "SELECT issue_id FROM work_nodes WHERE node_id = ?", (node,)
        )
        is None
    )
    status, body = await harness.post(
        "/dashboard/api/tasks/linear-sync", {"node_id": node}
    )
    assert [o["status"] for o in body["outcomes"]] == ["applied"]
    created = [key for key in linear.issues if key not in ("INFRA-1", "OTHER-1")]
    assert len(created) == 1  # the retry adopted, never duplicated
    request = json.loads(
        harness.database.scalar(
            "SELECT request_json FROM external_effects "
            "WHERE operation = 'task_issue_create' AND target = ?",
            (node,),
        )
    )
    assert uuid.UUID(request["issue_uuid"]).version == 4
    assert linear.issues[created[0]]["id"] == request["issue_uuid"]
    assert linear.issues[created[0]]["description"] == "Do x"
    assert (
        harness.database.scalar(
            "SELECT issue_id FROM work_nodes WHERE node_id = ?", (node,)
        )
        == created[0]
    )
    linear_state = _task(await harness.snapshot(), node)["plan"]["linear"]
    assert linear_state["issue_id"] == created[0]
    assert linear_state["local_only"] is False


@pytest.mark.asyncio
async def test_a_crash_before_the_effect_insert_commits_nothing(
    linear_harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task mutation, its event and its pending Linear effect are one
    transaction: failing the effect write leaves no edit behind."""

    harness, _ = linear_harness
    node = _seed_node(harness.database, "atomic", title="Atomic")
    await _link(harness, node, "INFRA-1", "link-atomic-0001")
    await harness.post("/dashboard/api/tasks/linear-sync", {"node_id": node})
    before = _dump(harness.database)
    from hermes_orchestrator import task_edits

    def boom(*args: Any, **kwargs: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(task_edits, "enqueue_title_sync_in", boom)
    response = await harness.client.post(
        "/dashboard/api/tasks/edit",
        json={
            "request_id": "atomic-edit-0001",
            "node_id": node,
            "expected_revision": harness.revision(node),
            "changes": {"title": "Lost"},
        },
        headers={"x-csrf-token": harness.csrf},
    )
    assert response.status_code == 500
    assert _dump(harness.database) == before


def test_pending_task_effects_never_hold_system_wind_down(database: Database) -> None:
    node = _seed_node(database, "winddown", title="W")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO external_effects(effect_id, adapter, operation, target, "
            "state, request_json, created_at, updated_at) VALUES "
            "(?, 'linear', 'task_sync', ?, 'pending', '{}', ?, ?)",
            (f"linear-task:{node}:sync:r2", node, NOW.isoformat(), NOW.isoformat()),
        )
        items = remaining_work(connection)
    assert not [item for item in items if item.kind == "external_effect"]


# -- route boundary ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_routes_require_the_csrf_token_and_refuse_with_zero_writes(
    harness: Harness,
) -> None:
    before = _dump(harness.database)
    response = await harness.client.post(
        "/dashboard/api/tasks",
        json={"request_id": "nocsrf-000000001", "project_key": PROJECT, "title": "X"},
    )
    assert (response.status_code, response.json()["code"]) == (403, "csrf_rejected")
    status, body = await harness.create(
        request_id="badkeys-00000001", title="X", extra=1
    )
    assert (status, body["code"]) == (400, "invalid_request")
    status, body = await harness.create(request_id="short", title="X")
    assert (status, body["code"]) == (400, "invalid_request_id")
    status, body = await harness.create(
        request_id="unknownproj-0001", title="X", project_key="nope"
    )
    assert (status, body["code"]) == (404, "unknown_project")
    assert _dump(harness.database) == before


@pytest.mark.asyncio
async def test_restricted_terms_are_redacted_and_flagged_read_only(
    harness: Harness,
) -> None:
    status, body = await harness.create(
        request_id="redact-000000001", title="Rotate", scope="rotate the api token"
    )
    assert status == 200
    assert body["plan"]["scope"] == "[redacted]"
    assert body["plan"]["redacted_fields"] == ["scope"]
    task = _task(await harness.snapshot(), body["node_id"])
    assert task["plan"]["redacted_fields"] == ["scope"]


@pytest.mark.asyncio
async def test_live_dashboard_renders_the_editor_config(harness: Harness) -> None:
    node = _seed_node(harness.database, "page", title="On the page")
    # INFRA-357: the plain route IS the live dashboard; the INFRA-352
    # ``?source=live`` opt-in still works and renders the same page.
    for path in ("/dashboard", "/dashboard?source=live"):
        response = await harness.client.get(path)
        assert response.status_code == 200
        page = response.text
        assert "DESIGN MOCKUP" not in page
        assert 'id="dashboard-config"' in page
        assert '"editable": true' in page
        assert '"mode"' not in page  # INFRA-560: one live page, no mockup mode
        assert "/static/task_editor.js" in page
        # INFRA-560: the page is a thin shell; its tasks arrive over
        # snapshot.json, not an inlined island.
        assert 'id="dashboard-snapshot"' not in page
        assert "On the page" not in page
    assert _task(await harness.snapshot(), node)["title"] == "On the page"


# -- the agent/operator CLI entry point for the same drain --------------------


def test_work_graph_linear_sync_cli_drains_through_the_configured_team(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import hermes_orchestrator.cli as cli_module
    import hermes_orchestrator.task_linear_sync as sync_module
    from hermes_orchestrator.task_edits import TaskEditService
    from tests.test_cli import base_arguments, invoke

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
        node = _seed_node(database, "cli", title="CLI task", project_key="demo")
        TaskEditService(database, project_keys=lambda: ("demo",)).link_linear(
            request_id="cli-link-0000001",
            node_id=node,
            expected_revision=int(
                database.scalar(
                    "SELECT plan_revision FROM work_nodes WHERE node_id = ?", (node,)
                )
            ),
            issue_id="INFRA-1",
        )
    finally:
        database.close()

    linear = FakeLinear()
    tokens: list[tuple[str, str]] = []

    class _Keychain:
        def read(self, service: str, account: str) -> str:
            tokens.append((service, account))
            return "linear-test-token"

    monkeypatch.setattr(cli_module, "Keychain", _Keychain)
    monkeypatch.setattr(sync_module, "LinearGraphQLTransport", lambda token: linear)

    result = invoke(
        [*base_arguments(configured_repo), "work-graph", "linear-sync", "--json"]
    )
    assert result.exit_code == 0, result.output
    outcomes = json.loads(result.stdout)["outcomes"]
    assert [(o["operation"], o["status"]) for o in outcomes] == [
        ("task_link", "applied")
    ]
    assert tokens == [("hermes-orchestrator-linear", "default")]
    again = invoke(
        [*base_arguments(configured_repo), "work-graph", "linear-sync", "--json"]
    )
    assert json.loads(again.stdout)["outcomes"] == []


@pytest.mark.asyncio
async def test_a_newer_sync_waits_for_an_in_flight_superseded_one(
    linear_harness,
) -> None:
    """Competing drains: while an older text is in flight to Linear, a
    newer edit supersedes it and a second drain may not start the newer
    sync until the older call ended -- Linear always ends on the newest."""

    import asyncio

    harness, linear = linear_harness
    node = _seed_node(harness.database, "order", title="Order")
    await _link(harness, node, "INFRA-1", "link-order-00001")
    drain_a = _drain(harness.database, linear)
    drain_b = _drain(harness.database, linear)
    await drain_a.run(node)  # link validated

    await harness.edit(node, harness.revision(node), "order-edit-00001", title="Old")
    gate = asyncio.Event()
    entered = asyncio.Event()
    original = linear.execute

    async def slow(operation: str, query: str, variables: dict) -> dict:
        if operation == "IssueUpdate" and variables["input"].get("title") == "Old":
            entered.set()
            await gate.wait()
        return await original(operation, query, variables)

    linear.execute = slow  # type: ignore[method-assign]
    in_flight = asyncio.create_task(drain_a.run(node))
    await entered.wait()
    status, _ = await harness.edit(
        node, harness.revision(node), "order-edit-00002", title="New"
    )
    assert status == 200
    blocked = await drain_b.run(node)
    assert [o.status for o in blocked] == ["busy"]
    gate.set()
    await in_flight
    applied = await drain_b.run(node)
    assert [o.status for o in applied] == ["applied"]
    assert linear.issues["INFRA-1"]["title"] == "New"
    recorded = harness.database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'task.linear_sync_recorded' "
        "AND aggregate_id = ?",
        (node,),
    )
    assert recorded >= 2


# -- merger correction 1dbbf5ad P1: refusals settle, no starvation, bounded --


@pytest.mark.asyncio
async def test_a_refused_title_update_fails_once_and_journals_nothing_more(
    linear_harness,
) -> None:
    harness, linear = linear_harness
    node = _seed_node(harness.database, "refused", title="Refused")
    await _link(harness, node, "INFRA-1", "link-refused-001")
    await harness.post("/dashboard/api/tasks/linear-sync", {"node_id": node})
    await harness.edit(node, harness.revision(node), "refused-edit-001", title="X")
    linear.fail["IssueUpdate"] = [RuntimeError("Linear GraphQL operation failed")]
    drain = _drain(harness.database, linear)
    outcomes = await drain.run(node)
    assert [(o.status, o.error) for o in outcomes] == [("failed", "linear_rejected")]
    events = harness.database.scalar("SELECT count(*) FROM events")
    calls = len(linear.calls)
    for _ in range(3):
        assert await drain.run(node) == []
    assert harness.database.scalar("SELECT count(*) FROM events") == events
    assert len(linear.calls) == calls
    sync = _task(await harness.snapshot(), node)["plan"]["linear"]["sync"]
    assert (sync["status"], sync["error"]) == ("failed", "linear_rejected")


@pytest.mark.asyncio
async def test_failing_effects_cannot_starve_a_newer_good_one(
    linear_harness,
) -> None:
    from hermes_orchestrator.task_edits import TaskEditService
    from hermes_orchestrator.task_linear_sync import DAEMON_TICK_LIMIT

    harness, linear = linear_harness
    service = TaskEditService(harness.database, project_keys=lambda: (PROJECT,))
    for index in range(DAEMON_TICK_LIMIT + 1):
        node = _seed_node(harness.database, f"bad{index}", title=f"Bad {index}")
        issue = f"BAD-{index + 1}"
        linear.unreachable.add(issue)
        service.link_linear(
            request_id=f"bad-link-{index:07d}",
            node_id=node,
            expected_revision=harness.revision(node),
            issue_id=issue,
        )
    good = _seed_node(harness.database, "good", title="Good")
    service.link_linear(
        request_id="good-link-000001",
        node_id=good,
        expected_revision=harness.revision(good),
        issue_id="INFRA-1",
    )
    drain = _drain(harness.database, linear)
    first = await drain.run(limit=DAEMON_TICK_LIMIT, honor_backoff=True)
    assert [o.status for o in first] == ["retrying"] * DAEMON_TICK_LIMIT
    second = await drain.run(limit=DAEMON_TICK_LIMIT, honor_backoff=True)
    assert ("task_link", "applied") in {(o.operation, o.status) for o in second}
    assert _task_link_state(harness.database, good) == "completed"
    # One journal event per effect entering ``retrying``, not per attempt.
    await drain.run(limit=DAEMON_TICK_LIMIT)
    retrying = harness.database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'task.linear_sync_recorded' "
        "AND payload_json LIKE '%retrying%'"
    )
    assert retrying == DAEMON_TICK_LIMIT + 1


@pytest.mark.asyncio
async def test_the_drain_is_bounded_in_time_and_leaves_the_effect_owed(
    linear_harness,
) -> None:
    import asyncio

    harness, linear = linear_harness
    node = _seed_node(harness.database, "slow", title="Slow")
    await _link(harness, node, "INFRA-1", "link-slow-000001")
    never = asyncio.Event()

    async def hang() -> None:
        await never.wait()

    linear.hang = hang
    drain = _drain(harness.database, linear)
    started = asyncio.get_running_loop().time()
    outcomes = await drain.run(node, deadline_seconds=0.2)
    assert asyncio.get_running_loop().time() - started < 2
    assert outcomes == []
    row = harness.database.execute(
        "SELECT state, claim_owner FROM external_effects WHERE target = ?", (node,)
    ).fetchone()
    assert (row["state"], row["claim_owner"]) == ("pending", None)
    linear.hang = None
    assert [o.status for o in await drain.run(node)] == ["applied"]


@pytest.mark.asyncio
async def test_linear_graphql_error_answers_are_not_transport_failures() -> None:
    from hermes_orchestrator.linear import LinearGraphQLTransport, LinearRateLimited

    answers = {
        "refused": httpx.Response(
            400, json={"errors": [{"message": "Entity not found"}]}
        ),
        "limited": httpx.Response(
            400,
            json={
                "errors": [{"message": "slow", "extensions": {"code": "RATELIMITED"}}]
            },
        ),
        "down": httpx.Response(503, text="unavailable"),
        "ok_error": httpx.Response(200, json={"errors": [{"message": "no"}]}),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return answers[json.loads(request.content)["variables"]["id"]]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        transport = LinearGraphQLTransport("token", client=http)
        for key in ("refused", "ok_error"):
            with pytest.raises(RuntimeError):
                await transport.execute("Issue", "q", {"id": key})
        with pytest.raises(LinearRateLimited):
            await transport.execute("Issue", "q", {"id": "limited"})
        with pytest.raises(httpx.HTTPStatusError):
            await transport.execute("Issue", "q", {"id": "down"})
