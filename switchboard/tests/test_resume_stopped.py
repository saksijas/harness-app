"""050 Task 5: Resume (spec 2026-11-03-048-050 §6; plan Q7, Q8, review
focus 3).

Failure modes, written before the code (AGENTS.md):
1. the stopped run itself is restarted (a new run of the task must resume
   the old session);
2. on another account the old session is resumed anyway (that account does
   not hold it): it must start fresh with the task restated and the tail;
3. a runtime that refuses the resume leaves the run failed instead of
   falling back;
4. a task with a live run, a closed task or a run with no session resumes;
5. a paused composed task or a stall is not resumed through its own path.
"""

import json

import pytest

from switchboard.core import account_state as st
from switchboard.core import recovery, transcript


async def stopped(harness, title="Fix login"):
    task = harness.core.create_task(title, "app")
    run = await harness.manager.start_task(task.id)
    transcript.append(harness.core, run.id, "assistant",
                      transcript.text_body("Edited core/login.py"))  # fmt: skip
    await harness.manager.stop(run.id, by="operator")
    return task.id, run.id


async def test_new_run_resumes_old_session(harness):
    core, manager, fake = harness.core, harness.manager, harness.fake
    tid, rid = await stopped(harness)
    got = await recovery.resume(manager, tid, by="operator", via="web")
    assert got["how"] == "resumed_run" and got["of"] == rid
    new = core.get_run(got["run_id"])
    assert new.id != rid and new.task_id == tid
    spec, prompt = fake.resumed[-1]
    assert spec.run_id == new.id
    assert new.session_id == f"sess-{rid}"
    assert prompt.startswith("You were stopped; continue from where you were.")
    assert core.get_run(rid).status == "stopped"


async def test_other_account_starts_fresh_with_tail(harness):
    core, manager, fake = harness.core, harness.manager, harness.fake
    tid, rid = await stopped(harness)
    st.set_usable(core, core.get_run(rid).account, False, "logged out")
    got = await recovery.resume(manager, tid, by="operator", via="web")
    new = core.get_run(got["run_id"])
    assert new.account != core.get_run(rid).account
    spec, prompt = fake.started[-1]
    assert spec.run_id == new.id
    assert "# Task: Fix login" in prompt
    assert "You were stopped; continue from where you were." in prompt
    assert "transcript_tail" in prompt and "Edited core/login.py" in prompt


async def test_refused_resume_falls_back(harness):
    core, manager, fake = harness.core, harness.manager, harness.fake
    tid, _rid = await stopped(harness)

    async def refuse(spec, prompt):
        raise RuntimeError("No conversation found with session ID")

    fake.resume = refuse
    got = await recovery.resume(manager, tid, by="operator", via="web")
    new = core.get_run(got["run_id"])
    assert new.status == "running"
    spec, prompt = fake.started[-1]
    assert spec.run_id == new.id and "Edited core/login.py" in prompt
    assert new.session_id == f"sess-{new.id}"  # the fresh session's


async def test_resume_refused_with_live_run(harness):
    core, manager = harness.core, harness.manager
    tid, rid = await stopped(harness)
    other = core.create_run(tid, "claude", "build", "claude-b", "/w", "b")
    core.set_run_status(other.id, "running")
    acts = {a["name"]: a for a in recovery.actions_for(core, manager.config, tid)}
    assert acts["resume"]["enabled"] is False
    with pytest.raises(ValueError, match="the task has a live run"):
        await manager.resume_stopped(rid)


async def test_closed_and_sessionless(harness):
    core, manager = harness.core, harness.manager
    tid, _rid = await stopped(harness)
    await manager.close_task(tid, "cancelled")
    with pytest.raises(recovery.Refused, match="closed: use Start over"):
        await recovery.resume(manager, tid, by="operator", via="web")
    task = core.create_task("No session", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    core.set_run_status(run.id, "stopped")
    with pytest.raises(ValueError, match="no session"):
        await manager.resume_stopped(run.id)


async def test_stall_is_continued(harness):
    core, manager = harness.core, harness.manager
    task = core.create_task("Stalled", "app")
    run = await manager.start_task(task.id)
    await manager.failed(run.id, "stalled", "quiet")
    q = core.pending_question_for(run.id)
    with core.tx():
        body = {**q.body, "stall": {"cause": "silent"}, "recommended": "retry"}
        core.conn.execute(
            "UPDATE questions SET body_json = ? WHERE id = ?",
            (json.dumps(body), q.id),
        )
    answered = []

    async def answer(qid, ans, **kw):
        answered.append((qid, ans))

    manager.answer = answer
    got = await recovery.resume(manager, task.id, by="operator", via="web")
    assert got["how"] == "continued" and answered == [(q.id, {"action": "retry"})]


async def test_paused_composed_unpauses(harness, config, monkeypatch):
    from switchboard.compose import admit, records
    from switchboard.workflow import control

    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"
    core, manager = harness.core, harness.manager
    got = admit.admit_composed(
        core, config, title="Login", repo="app", goal="Users can log in",
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    wf_id = records.get(core, got.task.id).workflow_id
    with core.tx():
        core.set_kv_tx(control.PAUSE_KV + wf_id, json.dumps({"by": "operator"}))
    calls = []

    async def fake_resume(engine, task_id, **kw):
        calls.append((task_id, kw))
        return {"resumed": True}

    monkeypatch.setattr(control, "resume", fake_resume)
    manager.workflow_guard = object()
    out = await recovery.resume(manager, got.task.id, by="operator", via="web")
    assert out["how"] == "unpaused"
    assert calls == [
        (got.task.id, {"by": "operator", "via": "web", "message_id": None})
    ]
