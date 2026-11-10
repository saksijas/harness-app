"""050 Task 9: `retry_task`, `resume_task`, `start_over_task` (spec
2026-11-03-048-050 §6, D12; plan Q12).

Failure modes, written before the code (AGENTS.md):
1. a wake that is not the user's own message retries, resumes or starts
   over a task (worker text must never do it);
2. the tools record the operator as the actor (they must say orchestrator);
3. Core's refusal is lost (the model must see why).
"""

import json

from switchboard.orchestrator.policy import TOOL_NAMES, USER_WAKE_TOOLS
from switchboard.orchestrator.tools import OrchestratorTools
from tests.workflow_fixtures import user_wake_context

NAMES = ("retry_task", "resume_task", "start_over_task")


async def _send(*_a, **_k):
    return None


def text(result):
    return result["content"][0]["text"]


def test_listed_as_user_wake_tools():
    for name in NAMES:
        assert name in TOOL_NAMES and name in USER_WAKE_TOOLS


async def test_refused_off_the_users_message(harness):
    from switchboard.orchestrator.agent import WakeContext

    task = harness.core.create_task("T", "app")
    tools = OrchestratorTools(
        harness.manager, _send, wake=WakeContext(kind="task_event")
    )
    for name in NAMES:
        got = await getattr(tools, name)({"task_id": task.id})
        assert got.get(
            "is_error"
        ) and "only during a wake caused by a user message" in text(got)


async def test_retry_on_the_users_message(harness):
    core, manager = harness.core, harness.manager
    task = core.create_task("T", "app")
    run = await manager.start_task(task.id)
    await manager.failed(run.id, "crash", "boom")
    tools = OrchestratorTools(manager, _send, wake=user_wake_context())
    got = await tools.retry_task({"task_id": task.id})
    assert not got.get("is_error"), got
    assert json.loads(text(got))["how"] == "answered"
    ev = [e for e in core.events_for("task", task.id) if e["kind"] == "task.retried"]
    assert ev[0]["by"] == "orchestrator"
    again = await tools.resume_task({"task_id": task.id})
    assert again.get("is_error") and "nothing is stopped or paused" in text(again)


async def test_start_over_on_the_users_message(harness):
    core, manager = harness.core, harness.manager
    task = core.create_task("Fix login", "app", body="b")
    tools = OrchestratorTools(manager, _send, wake=user_wake_context())
    got = await tools.start_over_task({"task_id": task.id, "keep_plan": False})
    assert not got.get("is_error"), got
    new = json.loads(text(got))["task_id"]
    assert core.get_task(new).title == "Fix login (attempt 2)"
    ev = [
        e for e in core.events_for("task", task.id) if e["kind"] == "task.restarted_as"
    ]
    assert ev[0]["by"] == "orchestrator"
