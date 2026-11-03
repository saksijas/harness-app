"""050 Task 4: Retry (spec 2026-11-03-048-050 §6, D8; plan Q5, review
focus 1, 2).

Failure modes, written before the code (AGENTS.md):
1. a manual failure's Retry starts a new session or a new run (it must
   answer the question `retry`: the same session, told why);
2. a stack review's failed step is answered with another action;
3. a composed task's Retry respawns the wrong agent, or twice on a double
   press;
4. the fourth Retry runs (the limit is 3);
5. a failure the orchestrator holds first cannot be retried by the operator;
6. a task with nothing failed, or a closed one, is retried.
"""

import pytest

from switchboard.compose import admit, records
from switchboard.compose import agents as compose_agents
from switchboard.core import recovery


def run_failure(harness):
    async def make(title="Fix login"):
        task = harness.core.create_task(title, "app")
        run = await harness.manager.start_task(task.id)
        await harness.manager.failed(run.id, "crash", "boom")
        return task.id, run.id

    return make


async def test_manual_answers_retry_same_session(harness):
    core, manager, fake = harness.core, harness.manager, harness.fake
    tid, rid = await run_failure(harness)()
    got = await recovery.retry(manager, tid, by="operator", via="web")
    assert got["how"] == "answered"
    assert core.get_run(rid).status == "running"
    spec, prompt = fake.resumed[-1]
    assert spec.run_id == rid and prompt.startswith("The previous attempt failed")
    assert len(core.list_runs(task_id=tid)) == 1
    assert recovery.retries_used(core, tid) == 1


async def test_retry_limit_refuses_fourth(harness):
    core, manager = harness.core, harness.manager
    tid, rid = await run_failure(harness)()
    for _ in range(3):
        await recovery.retry(manager, tid, by="operator", via="web")
        await manager.failed(rid, "crash", "again")
    acts = {a["name"]: a for a in recovery.actions_for(core, manager.config, tid)}
    assert acts["retry"] == {
        "name": "retry", "enabled": False,
        "why_not": "3 retries used: start over or ask in Chat",
    }  # fmt: skip
    with pytest.raises(recovery.Refused) as err:
        await recovery.retry(manager, tid, by="operator", via="web")
    assert err.value.status == 409 and "3 retries used" in err.value.detail


async def test_nothing_to_retry_and_closed(harness):
    core, manager = harness.core, harness.manager
    task = core.create_task("Fine", "app")
    await manager.start_task(task.id)
    with pytest.raises(recovery.Refused, match="nothing failed"):
        await recovery.retry(manager, task.id, by="operator", via="web")
    tid, _ = await run_failure(harness)("Closed")
    await manager.close_task(tid, "cancelled")
    acts = recovery.actions_for(core, manager.config, tid)
    assert acts[0]["why_not"] == "closed: use Start over"


async def test_retry_answers_held_question(harness):
    """Orchestrator first: a failure the orchestrator holds is still the
    operator's to retry."""
    core, manager = harness.core, harness.manager
    tid, rid = await run_failure(harness)()
    q = core.pending_question_for(rid)
    with core.tx():
        core.conn.execute(
            "UPDATE questions SET body_json ="
            " json_set(body_json, '$.orchestrator_first', json('true'))"
            " WHERE id = ?",
            (q.id,),
        )
    from switchboard.core.models import held_by_orchestrator

    assert held_by_orchestrator(core.get_question(q.id))
    got = await recovery.retry(manager, tid, by="operator", via="web")
    assert got["question_id"] == q.id
    assert core.get_question(q.id).answer == {"action": "retry"}


async def test_stack_step_answers_retry_step(harness, monkeypatch):
    from switchboard.core.models import Question

    core, manager = harness.core, harness.manager
    task = core.create_task("Review stack", "app")
    q = Question(
        id="wq_1", run_id=None, kind="failure",
        body={"actions": ["retry_step", "cancel"], "error_kind": "crash"},
        status="pending", answer=None, answered_by=None, answered_via=None,
        answered_at=None, created_at=core.now(), workflow_id="wf_1",
    )  # fmt: skip
    monkeypatch.setattr(recovery, "_workflow_failure", lambda core, tid: q)
    answered = []

    async def answer(qid, ans, **kw):
        answered.append((qid, ans))
        return q

    monkeypatch.setattr(manager, "answer", answer)
    await recovery.retry(manager, task.id, by="operator", via="web")
    assert answered == [("wq_1", {"action": "retry_step"})]


@pytest.fixture
def composed(harness, config):
    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"
    core = harness.core
    got = admit.admit_composed(
        core, config, title="Login", repo="app", goal="Users can log in",
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    ids = []
    for i in (1, 2):
        child = core.create_task(f"build {i}", "app", body=f"brief {i}")
        run = core.create_run(child.id, "claude", "build", "claude-a", "/w", "b")
        core.set_run_status(run.id, "failed" if i == 2 else "done", error_kind="crash")
        with core.tx():
            records.insert_agent_tx(
                core, agent_id=child.id, task_id=got.task.id, ordinal=i,
                capability="build", runtime="claude", account="claude-a",
                branch=f"sb/{child.id}", checkout_ref="a" * 40, state="stopped",
                brief_digest="d",
            )  # fmt: skip
            records.set_agent_run_tx(core, child.id, run.id)
        ids.append(child.id)
    return got.task.id, ids


async def test_composed_respawns_failed_agent_once(harness, composed, monkeypatch):
    parent, (_ok_agent, failed) = composed
    calls = []

    async def respawn(manager, core, config, agent_id, *, why):
        calls.append((agent_id, why))
        return records.agent(core, agent_id)

    monkeypatch.setattr(compose_agents, "respawn", respawn)
    got = await recovery.retry(harness.manager, parent, by="operator", via="web")
    assert got["how"] == "respawned" and got["of"] == failed
    assert calls[0][0] == failed
    assert "Failed at agent" in calls[0][1]
    # a second press: the agent was retried already
    with pytest.raises(recovery.Refused, match="nothing failed"):
        await recovery.retry(harness.manager, parent, by="operator", via="web")
    assert len(calls) == 1


async def test_retry_twice_one_respawn(harness, composed, monkeypatch):
    """Two presses at once: the event is written before the first await."""
    import asyncio

    parent, _ = composed
    calls = []

    async def respawn(manager, core, config, agent_id, *, why):
        calls.append(agent_id)
        await asyncio.sleep(0.01)
        return records.agent(core, agent_id)

    monkeypatch.setattr(compose_agents, "respawn", respawn)
    got = await asyncio.gather(
        recovery.retry(harness.manager, parent, by="operator", via="web"),
        recovery.retry(harness.manager, parent, by="operator", via="web"),
        return_exceptions=True,
    )
    assert len(calls) == 1
    assert sum(isinstance(g, recovery.Refused) for g in got) == 1
