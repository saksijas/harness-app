"""M4 Task 11a review findings (I1, I2, M1-M9), each pinned before its fix.

Failure modes:
(I1) a task closed while a step start is in flight gets a live agent run
     (create_run sets the cancelled task back to active), or is re-queued by
     a capacity wait; a run whose step closed during its start keeps running;
     a waiting step whose step closed meanwhile leaves the task queued;
(I2) a step start that met a busy workspace never wakes once the holder run
     ends `done` (no notification, the task is not queued);
(M1) recovery skips the intake write-back of a delivered workflow whose task
     is already closed;
(M3) an answer whose plan consumes a cycle past the cap (no extend_cap) is
     applied;
(M4) advance stops as "no progress" when an action only added a workspace or
     bumped a publication op's attempts;
(M5) a programming KeyError inside a step start is reported as a start
     refusal; an unregistered repo is not named;
(M6) the queue's wait type is private;
(M7) a retried step inherits the launch-time keys (template, its sha, the
     earlier operator note) of the step it retries;
(M9) workflow locks pile up for finished workflows.
"""

import asyncio
import json

import pytest

from switchboard.core import capacity
from switchboard.core import runs as runs_mod
from switchboard.core import service as service_mod
from switchboard.core.runs import _Waiting
from switchboard.core.store import new_id
from switchboard.workflow import engine as e
from switchboard.workflow import records as rec
from switchboard.workflow import transitions as tr
from tests import test_engine_core as tc

h = tc.h  # the Task 11a harness fixture


def block(monkeypatch, obj, name):
    """Make `obj.name` (async) wait on the returned event first."""
    gate = asyncio.Event()
    real = getattr(obj, name)

    async def blocked(*args, **kw):
        await gate.wait()
        return await real(*args, **kw)

    monkeypatch.setattr(obj, name, blocked)
    return gate


async def spin():
    for _ in range(20):
        await asyncio.sleep(0)


# --- I1 ----------------------------------------------------------------------


def test_core_refuses_runs_and_queueing_on_closed_tasks(h):
    for status in ("done", "cancelled"):
        task = h.core.create_task(f"t {status}", "app")
        h.core.set_task_status(task.id, status)
        with pytest.raises(service_mod.TaskClosedError):
            h.core.create_run(task.id, "claude", "build", "claude-a", "/w", "")
        with pytest.raises(service_mod.TaskClosedError):
            h.core.queue_task(task.id)
        assert h.core.get_task(task.id).status == status
        assert h.core.list_runs(task_id=task.id) == []


async def test_close_during_a_start_gets_no_live_run(h, monkeypatch):
    task, wf, _first = tc.make_wf(h)
    gate = block(monkeypatch, h.manager, "_effective_setup_bounded")
    adv = asyncio.create_task(h.engine.advance(wf))
    await spin()
    # The close waits for the in-flight start (the workflow lock): it runs
    # beside it and finishes after it.
    close = asyncio.create_task(h.manager.close_task(task.id, "cancelled"))
    await spin()
    assert h.core.get_task(task.id).status == "cancelled"
    gate.set()
    await asyncio.gather(adv, close)
    await h.engine.settle()
    assert h.core.get_task(task.id).status == "cancelled"
    assert h.claude.started == []
    assert all(
        r.status in ("done", "stopped") for r in h.core.list_runs(task_id=task.id)
    )
    assert rec.get_workflow(h.core, wf).status == "cancelled"
    assert rec.pending_question(h.core, wf) is None
    assert h.core.held_reservation(task.id) is None


async def test_close_during_a_capacity_wait_does_not_requeue(h, monkeypatch):
    until = h.core.clock().replace(year=2030)
    for alias in ("claude-a", "claude-b"):
        capacity.set_cooldown(h.core, alias, until)
    task, wf, _first = tc.make_wf(h)
    gate = block(monkeypatch, h.manager.repo_guard, "problem")
    adv = asyncio.create_task(h.engine.advance(wf))
    await spin()
    # The close waits for the in-flight start (the workflow lock): it runs
    # beside it and finishes after it.
    close = asyncio.create_task(h.manager.close_task(task.id, "cancelled"))
    await spin()
    assert h.core.get_task(task.id).status == "cancelled"
    gate.set()
    await asyncio.gather(adv, close)
    await h.engine.settle()
    assert h.core.get_task(task.id).status == "cancelled"
    assert rec.get_workflow(h.core, wf).status == "cancelled"


async def test_a_run_whose_step_closed_during_its_start_is_stopped(h, monkeypatch):
    task, wf, first = tc.make_wf(h)
    gate = block(monkeypatch, h.manager, "_effective_setup_bounded")
    adv = asyncio.create_task(h.engine.advance(wf))
    await spin()
    tr.cas_step(h.core, first, rec.OPEN_STATES, "cancelled")  # an answer closed it
    gate.set()
    await adv
    await h.engine.settle()
    (run,) = h.core.list_runs(task_id=task.id)
    assert run.status == "stopped"


async def test_a_wait_whose_step_closed_undoes_the_queueing(h, monkeypatch):
    until = h.core.clock().replace(year=2030)
    for alias in ("claude-a", "claude-b"):
        capacity.set_cooldown(h.core, alias, until)
    task, wf, first = tc.make_wf(h)
    gate = block(monkeypatch, h.manager.repo_guard, "problem")
    adv = asyncio.create_task(h.engine.advance(wf))
    await spin()
    with h.core.tx():  # the operator took it over meanwhile (manual)
        tr.cas_step_tx(h.core, first, rec.OPEN_STATES, "cancelled")
        tr.set_status_tx(h.core, wf, "manual", expect=("active",))
        h.core._set_task_status_tx(task.id, "draft")
    gate.set()
    await adv
    await h.engine.settle()
    assert h.core.get_task(task.id).status == "draft"


# --- I2 ----------------------------------------------------------------------


async def test_busy_workspace_wait_wakes_after_the_holder_ends_done(h):
    task, wf, first = tc.make_wf(h)
    assert h.core.claim_workspace(task.id, holder="other")
    holder = h.core.create_run(
        task.id, "claude", "plan", "claude-a", "/w", "", bind_reservation=True
    )
    h.engine.busy_retry_seconds = 0.05
    await h.engine.advance(wf)
    assert rec.get_step(h.core, first).state == "pending"
    assert "workspace busy" in h.engine.waiting_reason(wf)
    assert holder.id in h.engine.waiting_reason(wf)
    with h.core.tx():  # the holder ends inside a transaction: no notification
        h.core._set_run_status_tx(holder.id, "done", reason="output accepted")
    for _ in range(50):
        await asyncio.sleep(0.02)
        if rec.get_step(h.core, first).state == "running":
            break
    await h.engine.settle()
    assert rec.get_step(h.core, first).state == "running"


# --- M1 ----------------------------------------------------------------------


class Source:
    def __init__(self):
        self.calls = []

    async def on_delivered(self, task, receipt):
        self.calls.append(task.id)


SOURCES: dict = {}


async def test_recover_writes_back_a_delivered_workflow_with_a_closed_task(
    h, monkeypatch
):
    src = Source()
    SOURCES["conversation"] = src
    monkeypatch.setattr(e, "INTAKE_SOURCES", f"{__name__}:SOURCES")
    task, wf, first = tc.make_wf(h)
    with h.core.tx():
        h.core.conn.execute(
            "INSERT INTO task_sources (task_id, source, external_ref, brief_json,"
            " created_at) VALUES (?, 'conversation', NULL, '{}', ?)",
            (task.id, h.core.now()),
        )
        tr.cas_step_tx(h.core, first, rec.OPEN_STATES, "succeeded")
        tr.set_status_tx(h.core, wf, "delivered", expect=("active",))
    h.core.set_task_status(task.id, "done")
    h.engine.recover()
    await h.engine.settle()
    assert src.calls == [task.id]
    h.engine.recover()
    await h.engine.settle()
    assert src.calls == [task.id]  # once


# --- M3 ----------------------------------------------------------------------


async def test_a_cycle_past_the_cap_without_extension_is_refused(h):
    _task, wf, first = tc.make_wf(h)
    with h.core.tx():
        h.core.conn.execute(
            "UPDATE workflows SET cycles_used = cycle_cap WHERE id = ?", (wf,)
        )
    view = rec.load_view(h.core, wf)
    await h.engine.fail_step(
        view,
        rec.get_step(h.core, first),
        error_kind="x",
        detail="d",
        actions=["one_more_cycle", "manual", "cancel"],
        plan={"one_more_cycle": {"next": "build", "purpose": "correction",
                                 "cycle": True}},
    )  # fmt: skip
    q = rec.pending_question(h.core, wf)
    steps = len(rec.steps_of(h.core, wf))
    with pytest.raises(ValueError):
        await tc.answer(h, q, {"action": "one_more_cycle"})
    assert rec.pending_question(h.core, wf).id == q.id
    assert rec.get_workflow(h.core, wf).cycles_used == 5
    assert len(rec.steps_of(h.core, wf)) == steps


# --- M4 ----------------------------------------------------------------------


async def test_adding_a_workspace_counts_as_progress(h):
    task, wf, first = tc.make_wf(h)
    tc.to_freeze(h, first)

    async def fn(view, step, n):
        if n == 1:
            tr.add_workspace(
                h.core, task_id=task.id, kind="check", path=str(h.tmp / "chk")
            )
        else:
            tr.close_and_next(h.core, step.id, "succeeded", None)

    runner = tc.Recorder(fn)
    h.engine.runners["freeze"] = runner
    await h.engine.advance(wf)
    assert len(runner.calls) == 2


async def test_an_op_attempt_counts_as_progress(h):
    _task, wf, first = tc.make_wf(h)
    freeze = tc.to_freeze(h, first)
    now = h.core.now()
    cid, op = new_id("cd"), new_id("op")
    with h.core.tx():
        h.core.conn.execute(
            "INSERT INTO candidates (id, workflow_id, step_id, seq, branch, head_sha,"
            " tree_sha, base_sha, target_ref, target_sha, changed_json,"
            " files_changed, status, created_at, updated_at) VALUES (?, ?, ?, 1,"
            " 'b', ?, ?, ?, 'r', ?, '[]', 0, 'frozen', ?, ?)",
            (cid, wf, freeze, "a" * 40, "b" * 40, "c" * 40, "c" * 40, now, now),
        )
        h.core.conn.execute(
            "INSERT INTO publication_ops (id, workflow_id, candidate_id, kind,"
            " op_key, state, attempts, request_json, created_at, updated_at)"
            " VALUES (?, ?, ?, 'push', 'k', 'pending', 0, '{}', ?, ?)",
            (op, wf, cid, now, now),
        )

    async def fn(view, step, n):
        if n == 1:
            with h.core.tx():
                h.core.conn.execute(
                    "UPDATE publication_ops SET attempts = attempts + 1 WHERE id = ?",
                    (op,),
                )
        else:
            tr.close_and_next(h.core, step.id, "succeeded", None)

    runner = tc.Recorder(fn)
    h.engine.runners["freeze"] = runner
    await h.engine.advance(wf)
    assert len(runner.calls) == 2


# --- M5 ----------------------------------------------------------------------


async def test_a_key_error_bug_is_internal_not_a_start_refusal(h):
    _task, wf, _first = tc.make_wf(h)

    class Buggy(tc.Idle):
        async def start(self, view, step):
            return {}["oops"]

    h.engine.agent_steps = Buggy()
    await h.engine.advance(wf)
    q = rec.pending_question(h.core, wf)
    assert q.body["error_kind"] == "internal"


async def test_an_unregistered_repo_is_a_named_start_refusal(h):
    _task, wf, _first = tc.make_wf(h)
    h.config.repos.clear()
    await h.engine.advance(wf)
    q = rec.pending_question(h.core, wf)
    assert q.body["error_kind"] == "start_failed"
    assert "'app' is not registered" in q.body["detail"]
    assert "retry_step" in q.body["actions"]


# --- M6 / M7 / M9 ------------------------------------------------------------------


def test_the_wait_type_is_public():
    assert runs_mod.StartWaiting is _Waiting


def test_a_retry_drops_launch_time_keys(h):
    _task, _wf, first = tc.make_wf(h)
    inp = {"a": 1, "template": "plan-v1", "template_sha256": "f" * 64,
           "operator_note": "old note"}  # fmt: skip
    tr.cas_step(h.core, first, ("pending",), "pending", input=inp)
    body = e.failure_body(
        rec.get_step(h.core, first),
        error_kind="x",
        detail="d",
        actions=["retry_step", "retry_validation"],
    )
    for action in ("retry_step", "retry_validation"):
        retried = body["plan"][action]["input"]
        assert retried["a"] == 1 and retried["retry_of"] == first
        assert not {"template", "template_sha256", "operator_note"} & set(retried)
    json.dumps(body)


async def test_locks_of_finished_workflows_are_dropped(h):
    task, wf, _first = tc.make_wf(h)
    await h.engine.advance(wf)
    assert wf in h.engine._locks
    await h.manager.close_task(task.id, "cancelled")
    await h.engine.advance(wf)
    await h.engine.settle()
    assert wf not in h.engine._locks
