"""A task's worktree is locked to the runtime of its first run (M3b final
security review S1a, S4).

Each runtime trusts files in the worktree that the other may write: Codex's
workspaceWrite sandbox can write `.claude/settings.json`, whose `env` block
the Claude CLI applies on top of the git pin; a Claude build run can rewrite
`.codex/config.toml` for a later Codex run (M2). A persona's runtime can be
PATCHed after a task ran, so the task's next run would reuse the worktree on
the other runtime.

Failure modes pinned here:
1. Codex run on task T, persona PATCHed to Claude, start T: a Claude run starts.
2. The reverse (S4): Claude run on T, persona PATCHed to Codex, start T.
3. The refusal comes after a claim, a worktree or a run row: a held
   reservation blocks the task, or a run row is left behind.
4. The refusal is a crash text or a 500 instead of a readable reason: the API
   start is not a 409, the orchestrator's start_run not a tool error, the
   queue does not park the task (it would block the queue head forever).
5. The lock is too broad: a second run on the same runtime is refused.
"""

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from switchboard.core import persona_store
from switchboard.core.personas import PersonaSpec
from switchboard.core.runs import RuntimeLocked, RuntimeUnavailable
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.web.api import api_router, install_error_handlers, start_or_409
from tests.test_orchestrator_tools import error_text
from tests.test_persona_resolution import duo  # noqa: F401
from tests.workflow_fixtures import user_wake_context


def solo(core, runtime: str) -> str:
    """A build persona without plugins, so its runtime can be PATCHed."""
    spec = PersonaSpec(name="Solo", role="build", runtime=runtime, capability="build")
    return persona_store.create_persona(core, spec).id


async def ran_on(duo, first: str):  # noqa: F811
    """Task T, one finished run on `first`, then the persona moved over."""
    persona = solo(duo.core, first)
    task = duo.core.create_task("T", "app", runtime=first, persona_id=persona)
    run = await duo.manager.start_task(task.id)
    assert run is not None and run.runtime == first
    await duo.manager.stop(run.id)
    other = "claude" if first == "codex" else "codex"
    persona_store.patch_persona(duo.core, persona, {"runtime": other})
    return task, run, other


@pytest.mark.parametrize("first", ["codex", "claude"])
async def test_a_task_cannot_switch_runtime(duo, first) -> None:  # noqa: F811
    task, run, other = await ran_on(duo, first)
    started = {"claude": len(duo.claude.started), "codex": len(duo.codex.started)}
    with pytest.raises(RuntimeLocked) as caught:
        await duo.manager.start_task(task.id)
    assert isinstance(caught.value, RuntimeUnavailable)  # API/tool/queue paths
    text = str(caught.value)
    assert first in text and other in text and task.id in text
    assert "new task" in text  # tells the operator what to do
    # Nothing happened: no run row, no claim held, no session opened.
    assert [r.id for r in duo.core.list_runs(task_id=task.id)] == [run.id]
    assert duo.core.held_reservation(task.id) is None
    assert started == {
        "claude": len(duo.claude.started),
        "codex": len(duo.codex.started),
    }


async def test_the_same_runtime_may_run_the_task_again(duo) -> None:  # noqa: F811
    task, run, _ = await ran_on(duo, "codex")
    persona_store.patch_persona(
        duo.core, duo.core.get_task(task.id).persona_id, {"runtime": "codex"}
    )
    again = await duo.manager.start_task(task.id)
    assert again is not None and again.id != run.id and again.runtime == "codex"


async def test_the_api_answers_409(duo) -> None:  # noqa: F811
    task, _, _ = await ran_on(duo, "codex")
    with pytest.raises(HTTPException) as caught:
        await start_or_409(duo.manager, task.id)
    assert caught.value.status_code == 409
    assert "codex" in caught.value.detail


async def test_the_orchestrator_gets_a_readable_tool_error(duo) -> None:  # noqa: F811
    task, run, _ = await ran_on(duo, "codex")

    async def send(text: str) -> None:
        return None

    # M4 final security review (I2), a deliberate change: a user-message wake.
    tools = OrchestratorTools(duo.manager, send, wake=user_wake_context())
    text = error_text(await tools.start_run({"task_id": task.id}))
    assert "codex" in text and "failed:" not in text and "Traceback" not in text
    assert [r.id for r in duo.core.list_runs(task_id=task.id)] == [run.id]


async def test_the_queue_parks_a_locked_task(duo) -> None:  # noqa: F811
    task, run, _ = await ran_on(duo, "claude")
    duo.core.queue_task(task.id)
    assert await duo.manager.pump_queue() == []
    assert duo.core.get_task(task.id).status == "draft"
    failed = [
        e
        for e in duo.core.events_for("task", task.id)
        if e["kind"] == "task.start_failed"
    ]
    assert failed and "claude" in failed[-1]["error"]
    assert [r.id for r in duo.core.list_runs(task_id=task.id)] == [run.id]


async def test_queueing_a_locked_task_is_a_409_over_http(duo) -> None:  # noqa: F811
    """POST /api/tasks/{id}/queue refuses up front with the lock reason,
    instead of a 200 and a later park by the pump."""
    task, run, _ = await ran_on(duo, "codex")
    # A locked task is a draft again once the pump has parked it.
    duo.core.queue_task(task.id)
    assert await duo.manager.pump_queue() == []
    assert duo.core.get_task(task.id).status == "draft"
    parked = len(failures(duo, task.id))
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(api_router(duo.manager), prefix="/api")
    client = TestClient(app)
    r = client.post(
        f"/api/tasks/{task.id}/queue",
        headers={"Tailscale-User-Login": "me@example.com"},
    )
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert "codex" in detail and "claude" in detail and "new task" in detail
    assert duo.core.get_task(task.id).status == "draft"  # not queued
    assert len(failures(duo, task.id)) == parked  # refused, not parked again
    assert [r.id for r in duo.core.list_runs(task_id=task.id)] == [run.id]


def failures(duo, task_id: str) -> list[dict]:  # noqa: F811
    return [
        e
        for e in duo.core.events_for("task", task_id)
        if e["kind"] == "task.start_failed"
    ]
