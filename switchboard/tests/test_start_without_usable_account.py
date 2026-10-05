""" "Start now" when the runtime has no usable account (M3b final review, P1).

The rule, the same in `RunManager.start_task`/`pump_queue`, the API and the
orchestrator:
(a) no account CONFIGURED for the resolved runtime: refused before the task
    is created, so nothing is created (API 422, orchestrator tool error);
(b) accounts configured but all disabled or cooling down: capacity, not a
    refusal. "Start now" queues the task (201, with a note), and the queue
    keeps it QUEUED until an account is usable again.

Failure modes, written before the fix:
- start with every account disabled answers 409 and leaves a draft; each
  retry adds another draft (the M3b regression: M3a queued it);
- the pump parks such a task as a draft, so re-enabling an account does not
  start it;
- the 201 does not say why nothing started, so the caller retries;
- a runtime with no configured account at all creates a task anyway.
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import account_state, capacity
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.web.api import api_router, install_error_handlers
from tests.workflow_fixtures import user_wake_context

H = {"Tailscale-User-Login": "me@example.com"}
START = {"title": "T", "repo": "app", "start": True}


def disable_all(core) -> None:
    for alias in ("claude-a", "claude-b"):
        capacity.mark_unusable(core, alias)


@pytest.fixture
def api(harness):
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(api_router(harness.manager), prefix="/api")
    harness.client = TestClient(app)
    return harness


@pytest.fixture
def tools(harness):
    async def send(text: str) -> None:
        return None

    # M4 final security review (I2), a deliberate change: a user-message wake.
    harness.tools = OrchestratorTools(harness.manager, send, wake=user_wake_context())
    return harness


def statuses(core) -> list[str]:
    return sorted(t.status for t in core.list_tasks())


def test_api_start_with_every_account_disabled_queues_with_a_note(api) -> None:
    disable_all(api.core)
    for _ in range(3):  # retries must not pile up drafts
        r = api.client.post("/api/tasks", headers=H, json=START)
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["status"] == "queued"
        assert "usable account" in out["note"] and "claude" in out["note"]
    assert statuses(api.core) == ["queued"] * 3
    assert api.core.list_runs() == []
    assert not any(
        e["kind"] == "task.start_failed"
        for t in api.core.list_tasks()
        for e in api.core.events_for("task", t.id)
    )


def test_api_start_with_free_capacity_has_no_note(api) -> None:
    r = api.client.post("/api/tasks", headers=H, json=START)
    assert r.status_code == 201 and r.json()["status"] == "active"
    assert r.json()["note"] is None


def test_api_start_with_cooling_accounts_queues_with_a_note(api) -> None:
    until = api.core.clock().replace(year=2100)
    for alias in ("claude-a", "claude-b"):
        capacity.set_cooldown(api.core, alias, until)
    r = api.client.post("/api/tasks", headers=H, json=START)
    assert r.status_code == 201 and r.json()["status"] == "queued"
    assert "usable account" in r.json()["note"]


def test_api_start_with_no_account_configured_creates_nothing(api) -> None:
    api.manager.config.accounts.clear()
    for _ in range(3):
        r = api.client.post("/api/tasks", headers=H, json=START)
        assert r.status_code == 422
        assert "no account configured for runtime 'claude'" in r.text
    assert api.core.list_tasks() == []


async def test_orchestrator_start_with_every_account_disabled_queues(tools) -> None:
    disable_all(tools.core)
    for _ in range(2):
        result = await tools.tools.create_task(
            {"title": "A", "body": "", "repo": "app", "start": True}
        )
        assert not result.get("is_error"), result
        out = json.loads(result["content"][0]["text"])
        assert out["status"] == "queued"
        assert "usable account" in out["note"] and "claude" in out["note"]
        assert "run_id" not in out
    assert statuses(tools.core) == ["queued", "queued"]
    assert tools.core.list_runs() == []


async def test_orchestrator_start_with_no_account_configured_is_an_error(
    tools,
) -> None:
    tools.manager.config.accounts.clear()
    for _ in range(2):
        result = await tools.tools.create_task(
            {"title": "A", "body": "", "repo": "app", "start": True}
        )
        assert result.get("is_error") is True
        assert "no account configured" in result["content"][0]["text"]
    assert tools.core.list_tasks() == []


async def test_orchestrator_start_run_of_a_draft_queues_it(tools) -> None:
    disable_all(tools.core)
    task = tools.core.create_task("D", "app")
    result = await tools.tools.start_run({"task_id": task.id})
    out = json.loads(result["content"][0]["text"])
    assert not result.get("is_error") and out["status"] == "queued"
    assert "usable account" in out["note"]


async def test_pump_keeps_the_task_queued_until_an_account_is_enabled(
    harness,
) -> None:
    disable_all(harness.core)
    task = harness.core.create_task("Q", "app", queued=True)
    for _ in range(3):
        assert await harness.manager.pump_queue() == []
    assert harness.core.get_task(task.id).status == "queued"
    assert harness.core.list_runs() == []
    assert not any(
        e["kind"] == "task.start_failed"
        for e in harness.core.events_for("task", task.id)
    )
    # start_task itself queues (never raises) for a draft as well.
    draft = harness.core.create_task("D", "app")
    assert await harness.manager.start_task(draft.id) is None
    assert harness.core.get_task(draft.id).status == "queued"
    assert harness.core.held_reservation(draft.id) is None
    capacity.enable_account(harness.core, "claude-a")
    capacity.enable_account(harness.core, "claude-b")  # one run per account
    started = await harness.manager.pump_queue()
    assert [r.task_id for r in started] == [task.id, draft.id]


def test_api_start_with_every_account_operator_disabled_queues_with_a_note(
    api,
) -> None:
    # M3c Task 1 review: operator-disabled (not just unusable) is capacity too.
    for alias in ("claude-a", "claude-b"):
        account_state.set_disabled(api.core, alias, True, "operator")
    r = api.client.post("/api/tasks", headers=H, json=START)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["status"] == "queued"
    assert "disabled" in out["note"]
    (task,) = api.core.list_tasks()
    assert (task.id, task.status) == (out["id"], "queued")
    assert api.core.list_runs() == []
