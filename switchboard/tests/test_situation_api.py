"""050 Tasks 2, 6, 8: the card's routes (spec 2026-11-03-048-050 §5, §6).

Failure modes, written before the code (AGENTS.md):
1. an unknown task is a 200 (or a 500);
2. Explain is recorded as an `ask`, asks something else than Core's fixed
   question, or is not about the run it names.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import agent_ask, capacity
from switchboard.core.model_call import ModelResult
from switchboard.core.runs import RunManager
from switchboard.web.api import api_router
from tests.test_stream import H


class Model:
    def __init__(self):
        self.prompts = []

    def account(self):
        return "claude-a"

    async def ask(self, prompt, *, system, model, max_tokens=None):
        self.prompts.append(prompt)
        return ModelResult("It ran pytest; a test failed.", 0.0)


@pytest.fixture
def world(config, core):
    capacity.sync_accounts(core, config.accounts)
    manager = RunManager(core, config, {})
    model = Model()
    app = FastAPI()
    app.include_router(api_router(manager, ask_client=lambda: model), prefix="/api")
    client = TestClient(app)
    client.model = model
    return client, core


def test_situation_404(world):
    client, _ = world
    r = client.get("/api/tasks/t_nope/situation", headers=H)
    assert r.status_code == 404


def test_situation_shape(world):
    client, core = world
    task = core.create_task("Fix login", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    core.set_run_status(run.id, "stopped", by="operator")
    r = client.get(f"/api/tasks/{task.id}/situation", headers=H)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["why_stopped"]["kind"] == "stopped"
    assert got["why_stopped"]["by"] == "operator"
    assert got["subject_run_id"] == run.id


def test_explain_kind_and_question(world):
    client, core = world
    task = core.create_task("Fix login", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    r = client.post(f"/api/agents/{run.id}/explain", headers=H)
    assert r.status_code == 202, r.text
    ask_id = r.json()["ask_id"]
    row = core.conn.execute(
        "SELECT kind, parent_id FROM agent_sessions WHERE id = ?", (ask_id,)
    ).fetchone()
    assert (row["kind"], row["parent_id"]) == ("explain", run.id)
    first = core.conn.execute(
        "SELECT body FROM agent_transcript WHERE agent_id = ? ORDER BY seq LIMIT 1",
        (ask_id,),
    ).fetchone()["body"]
    assert first == agent_ask.EXPLAIN_QUESTION
    assert client.post("/api/agents/r_nope/explain", headers=H).status_code == 404


# 050 Task 6: Retry and Resume routes
def test_retry_and_resume_refusals(world):
    client, core = world
    task = core.create_task("Fine", "app")
    r = client.post(f"/api/tasks/{task.id}/retry", headers=H)
    assert r.status_code == 409
    assert r.json()["detail"] == "nothing failed that a retry can run again"
    r = client.post(f"/api/tasks/{task.id}/resume", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == "nothing is stopped or paused"
    assert client.post("/api/tasks/t_nope/retry", headers=H).status_code == 404
    got = client.get(f"/api/tasks/{task.id}/situation", headers=H).json()
    assert [a["name"] for a in got["actions"]] == ["retry", "resume", "start_over"]


def test_writes_are_same_origin(world):
    client, core = world
    task = core.create_task("Fine", "app")
    r = client.post(
        f"/api/tasks/{task.id}/retry",
        headers={**H, "Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert r.status_code == 403


# 050 Task 8: Start over
def test_start_over_route(world):
    client, core = world
    task = core.create_task("Fix login", "app", body="b")
    r = client.post(f"/api/tasks/{task.id}/start-over", json={}, headers=H)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["title"] == "Fix login (attempt 2)"
    assert got["warnings"][0].startswith("the new task did not start")
    again = client.post(f"/api/tasks/{task.id}/start-over", json={}, headers=H)
    assert again.status_code == 409
    assert again.json()["detail"].startswith("started over already as")
