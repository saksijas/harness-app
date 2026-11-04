"""050 Task 1: who stopped a run is recorded (spec 2026-11-03-048-050 §5,
D11; plan Q2).

Failure modes, written before the code (AGENTS.md):
1. the stop's `run.status` event carries no `by`, so the card cannot say who;
2. an operator's stop (the API) is recorded as Core's, or the orchestrator's
   as the operator's;
3. a close's stops lose the closer;
4. a caller that passes nothing is recorded as the operator (it must be core).
"""

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.web.api import api_router
from tests.test_stream import H


def stop_event(core, run_id):
    rows = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = 'run' AND subject_id = ?"
        " AND kind = 'run.status' ORDER BY id",
        (run_id,),
    ).fetchall()
    data = [json.loads(r["data_json"]) for r in rows]
    return [d for d in data if d.get("status") == "stopped"][-1]


async def started(harness, title="T"):
    task = harness.core.create_task(title, "app")
    return await harness.manager.start_task(task.id)


async def test_stop_records_by_and_reason(harness):
    run = await started(harness)
    await harness.manager.stop(run.id, by="operator", reason="enough")
    ev = stop_event(harness.core, run.id)
    assert ev["by"] == "operator" and ev["reason"] == "enough"


async def test_default_is_core(harness):
    run = await started(harness)
    await harness.manager.stop(run.id)
    ev = stop_event(harness.core, run.id)
    assert ev["by"] == "core" and "reason" not in ev


async def test_close_task_passes_by(harness):
    run = await started(harness)
    await harness.manager.close_task(run.task_id, "cancelled", by="operator")
    ev = stop_event(harness.core, run.id)
    assert ev["by"] == "operator" and ev["reason"] == "close"


async def test_api_stop_is_operator(harness):
    run = await started(harness)
    app = FastAPI()
    app.include_router(api_router(harness.manager), prefix="/api")
    with TestClient(app) as client:
        r = client.post(f"/api/runs/{run.id}/stop", headers=H)
        assert r.status_code == 200, r.text
    assert stop_event(harness.core, run.id)["by"] == "operator"


async def test_orchestrator_stop_run_is_orchestrator(harness):
    from switchboard.orchestrator.tools import OrchestratorTools
    from tests.workflow_fixtures import user_wake_context

    async def send(*_a, **_k):
        return None

    run = await started(harness)
    tools = OrchestratorTools(harness.manager, send, wake=user_wake_context())
    out = await tools.stop_run({"run_id": run.id})
    assert not out.get("is_error"), out
    assert stop_event(harness.core, run.id)["by"] == "orchestrator"
