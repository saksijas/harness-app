"""The generic delivery engine (its loop, failure questions, step-run starts,
capacity waits, closes and recovery), over the shared `world` fixture and a
test kind (`workflow_fixtures.RunKind`: real step runs through the real
`AgentSteps` base). 031 Task 14 ported these from test_engine_core.py,
test_engine_review_fixes.py and test_agent_steps_review_fixes.py, which
drove them through Deliver's recipe (gone with B); what only Deliver did
(its plan gate, Core steps, publication and cycles) went with it.

Failure modes, written down before the code (M4 Tasks 11a and 11b, their
reviews and the Wave 1 carry-overs):
(1) `advance` racing itself for one workflow performs an action twice; a
    `Conflict` escapes as an error instead of re-deciding, or a Conflict
    that changes nothing is retried silently forever;
(2) an exception inside an action (a bug, a KeyError, a broken invariant)
    leaves the workflow with no open step and no question;
(3) a failure question offers `retry_step` that cannot be carried out, or
    answering it with a note does not reopen the same step kind with the
    note (an unexpected exception, a stopped step run, every start refusal,
    a failed step left without a question); a retry inherits the
    launch-time keys of the step it retries;
(4) the engine touches SQLite from a worker thread;
(5) `recover()` awaits an `advance`; a recorded `workflow.close_failed` is
    never replayed, or replayed twice;
(6) a capacity wait does not reach the queue as `_Waiting`, so FIFO per
    runtime breaks; its reason does not name each account;
(7) a task closed while a step start is in flight gets a live run or is
    re-queued; a run whose step closed during its start keeps running; a
    close's run stops raise a failure question; an adopted run with no live
    workspace is kept running;
(8) a busy-workspace wait never wakes once the holder ends `done`;
(9) workflow locks pile up for finished workflows, or a lock with a waiter
    is dropped;
(10) a manual task closed while the pump starts it breaks the pump, the
    API or the orchestrator's start; a run question of a closed task is
    answerable.
"""

import asyncio
import json
import threading
from datetime import timedelta

import pytest
from fastapi import HTTPException

from switchboard.core import capacity
from switchboard.core import runs as runs_mod
from switchboard.core import service as service_mod
from switchboard.core.runs import StepLaunch, _Waiting
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.web.api import start_or_409
from switchboard.workflow import engine as e
from switchboard.workflow import records as rec
from switchboard.workflow import transitions as tr
from tests import workflow_fixtures
from tests.workflow_fixtures import kind_wf

world = workflow_fixtures.world
run_kind = workflow_fixtures.run_kind
NOTE = "use the staging db"


async def spin():
    for _ in range(20):
        await asyncio.sleep(0)


def block(monkeypatch, obj, name):
    """Make `obj.name` (async) wait on the returned event first."""
    gate = asyncio.Event()
    real = getattr(obj, name)

    async def blocked(*args, **kw):
        await gate.wait()
        return await real(*args, **kw)

    monkeypatch.setattr(obj, name, blocked)
    return gate


def scripted_start(monkeypatch, kind, fn):
    """The kind's step start runs `fn(view, step, n)` (n counts the calls)
    instead; returns the list of step ids it was called with."""
    calls: list[str] = []

    async def start(view, step):
        calls.append(step.id)
        await fn(view, step, len(calls))

    monkeypatch.setattr(kind.steps, "start", start)
    return calls


def pending(world, wf):
    return rec.pending_question(world.core, wf)


def cool(world, *aliases, hours=3):
    until = world.core.clock() + timedelta(hours=hours)
    for alias in aliases:
        capacity.set_cooldown(world.core, alias, until)
    return until


# --- (1) one advance at a time; Conflict re-decides -------------------------


async def test_concurrent_advance_runs_once(world, run_kind, monkeypatch):
    _, wf, _step = kind_wf(world)
    gate = asyncio.Event()

    async def block_then_close(view, step, n):
        await gate.wait()
        tr.close_and_next(world.core, step.id, "succeeded", None)

    calls = scripted_start(monkeypatch, run_kind, block_then_close)
    a = asyncio.create_task(world.engine.advance(wf))
    b = asyncio.create_task(world.engine.advance(wf))
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(calls) == 1
    gate.set()
    await asyncio.gather(a, b)
    await world.settle()
    assert len(calls) == 1
    assert pending(world, wf) is None


async def test_conflict_re_decides_instead_of_failing(world, run_kind, monkeypatch):
    _, wf, _step = kind_wf(world)

    async def racy(view, step, n):
        if n == 1:
            raise tr.Conflict("someone moved it")
        tr.close_and_next(world.core, step.id, "succeeded", None)

    calls = scripted_start(monkeypatch, run_kind, racy)
    await world.advance(wf)
    assert len(calls) == 2
    assert pending(world, wf) is None


async def test_a_conflict_that_changes_nothing_is_not_retried_silently(
    world, run_kind, monkeypatch
):
    _, wf, step = kind_wf(world)

    async def always(view, s, n):
        raise tr.Conflict("stuck")

    calls = scripted_start(monkeypatch, run_kind, always)
    await world.advance(wf)
    assert len(calls) == 2
    assert world.step(step).state == "failed"
    q = pending(world, wf)
    assert q.body["error_kind"] == "internal" and "stuck" in q.body["detail"]
    assert "retry_step" in q.body["actions"]


# --- (2) + (3) failure questions and their retry_step -----------------------


@pytest.mark.parametrize(
    ("exc", "detail"),
    [
        (RuntimeError("boom"), "boom"),
        (KeyError("oops"), "oops"),  # a bug, never a start refusal (M5)
        (e.InvariantBroken("the snapshot is missing"), "the snapshot is missing"),
    ],
)
async def test_an_exception_fails_the_step_with_an_internal_question(
    world, run_kind, exc, detail
):
    _, wf, step = kind_wf(world)
    run_kind.steps.raise_on_start = exc
    await world.advance(wf)
    assert world.step(step).state == "failed"
    q = pending(world, wf)
    assert q.kind == "failure" and q.step_id == step
    assert q.body["error_kind"] == "internal" and detail in q.body["detail"]
    assert q.body["actions"] == ["retry_step", "cancel"]  # a stack step: no manual
    assert q.body["plan"]["retry_step"] == {
        "next": "review_pr",
        "purpose": "retry",
        "input": {
            "position": 1,
            "count": 2,
            "retry_of": step,
            "purpose_of_retry": "initial",
        },
    }
    assert rec.get_workflow(world.core, wf).status == "waiting_operator"
    assert ("workflow_question", {"question_id": q.id}) in world.notified


async def _site_internal(world, kind):
    _, wf, step = kind_wf(world)
    kind.steps.raise_on_start = RuntimeError("boom")
    await world.advance(wf)
    return wf, step, "internal"


async def _site_run_stopped(world, kind):
    _, wf, step = kind_wf(world)
    await world.advance(wf)
    run = world.run_of(step)
    assert run is not None and run.status == "running"
    await world.manager.stop(run.id)  # the operator's stop button
    await world.settle()
    return wf, step, "run_stopped"


async def _site_persona_mismatch(world, kind):
    _, wf, step = kind_wf(world)
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE workflows SET personas_json = ? WHERE id = ?",
            (json.dumps({"pr": "p_gone", "stack": "p_gone"}), wf),
        )
    await world.advance(wf)
    q = pending(world, wf)
    assert "unknown persona p_gone" in q.body["detail"]
    return wf, step, "start_failed"


async def _site_runtime_unavailable(world, kind):
    _, wf, step = kind_wf(world)
    world.manager.runtimes.pop("codex")
    await world.advance(wf)
    q = pending(world, wf)
    assert "runtime 'codex' is not available" in q.body["detail"]
    world.manager.runtimes["codex"] = world.codex
    return wf, step, "start_failed"


async def _site_failed_without_question(world, kind):
    _, wf, step = kind_wf(world)
    # A crash between closing the step `failed` and raising its question.
    tr.cas_step(world.core, step, ("pending",), "failed", error="disk full")
    await world.advance(wf)
    q = pending(world, wf)
    assert q.body["detail"] == "disk full"
    return wf, step, "step_failed"


SITES = {
    "internal": _site_internal,
    "run_stopped": _site_run_stopped,
    "persona_mismatch": _site_persona_mismatch,
    "runtime_unavailable": _site_runtime_unavailable,
    "failed_without_question": _site_failed_without_question,
}


@pytest.mark.parametrize("site", sorted(SITES))
async def test_retry_step_default_plan_and_note(world, run_kind, site):
    wf, step_id, error_kind = await SITES[site](world, run_kind)
    await world.settle()
    q = pending(world, wf)
    assert q is not None and q.kind == "failure"
    assert q.body["error_kind"] == error_kind
    assert "retry_step" in q.body["actions"] and "retry_step" in q.body["plan"]
    # The refusal is fixed before the operator retries.
    run_kind.steps.raise_on_start = None
    run_kind.action = lambda s: e.Wait("fixed")
    await world.answer(q.id, {"action": "retry_step", "note": NOTE})
    steps = world.steps(wf)
    old = next(s for s in steps if s.id == step_id)
    new = steps[steps.index(old) + 1]
    assert (new.kind, new.purpose) == ("review_pr", "retry")
    launched = ("template", "template_sha256")  # a retry drops them (M7)
    assert new.input == {
        **{k: v for k, v in old.input.items() if k not in launched},
        "retry_of": step_id,
        "purpose_of_retry": old.purpose,
        "operator_note": NOTE,
    }
    assert world.core.get_question(q.id).status == "answered"


def test_a_retry_drops_launch_time_keys(world):
    _, _wf, step = kind_wf(world)
    inp = {"a": 1, "template": "review-stack-v1", "template_sha256": "f" * 64,
           "operator_note": "old note"}  # fmt: skip
    tr.cas_step(world.core, step, ("pending",), "pending", input=inp)
    body = e.failure_body(
        world.step(step), error_kind="x", detail="d", actions=["retry_step"]
    )
    retried = body["plan"]["retry_step"]["input"]
    assert retried["a"] == 1 and retried["retry_of"] == step
    assert not {"template", "template_sha256", "operator_note"} & set(retried)
    json.dumps(body)


# --- (4) the engine never touches SQLite from a thread ----------------------


class LoopOnlyConn:
    """A sqlite3 connection proxy that records any use from another thread."""

    def __init__(self, conn):
        self._conn = conn
        self._owner = threading.get_ident()
        self.violations: list[str] = []

    def __getattr__(self, name):
        if threading.get_ident() != self._owner:
            self.violations.append(name)
        return getattr(self._conn, name)


async def test_engine_never_touches_sqlite_from_a_thread(world, run_kind):
    guarded = LoopOnlyConn(world.core.conn)
    world.core.conn = guarded  # type: ignore[assignment]
    task_id, wf, step = kind_wf(world)
    await world.advance(wf)
    run = world.run_of(step)
    await world.manager.turn_finished(run.id, "done")
    await world.settle()
    with world.core.tx():
        tr.add_workspace_tx(
            world.core, task_id=task_id, kind="review", path=str(world.tmp / "gone")
        )
    await world.manager.close_task(task_id, "cancelled")
    await world.settle()
    assert rec.live_workspaces(world.core, task_id) == []
    assert guarded.violations == []


# --- (5) recovery -------------------------------------------------------------


async def test_recover_kicks_and_never_waits(world, run_kind, monkeypatch):
    forever = asyncio.Event()
    entered: list[str] = []

    async def hang(view, step, n):
        entered.append(view.workflow.id)
        await forever.wait()

    scripted_start(monkeypatch, run_kind, hang)
    wfs = [kind_wf(world, title=f"t{i}")[1] for i in range(2)]
    # A waiting_operator workflow is not kicked (it waits on its question).
    _, other, other_step = kind_wf(world, title="waits")
    view = world.view(other)
    await world.engine.fail_step(
        view, world.step(other_step), error_kind="x", detail="d", actions=["cancel"]
    )
    world.engine.recover()  # a plain call: returns at once
    for _ in range(10):
        await asyncio.sleep(0)
    assert sorted(entered) == sorted(wfs)
    await world.engine.stop()
    assert all(t.done() for t in list(world.engine._tasks)) or not world.engine._tasks
    assert world.engine.kick(wfs[0]) is None  # stopped: no new work


async def test_recover_replays_a_recorded_close_failure(world, run_kind, monkeypatch):
    task_id, wf, _step = kind_wf(world)
    with world.core.tx():
        tr.add_workspace_tx(
            world.core, task_id=task_id, kind="review", path=str(world.tmp / "r")
        )
    real = world.engine._release_workspaces
    fails = [True]

    async def flaky(task, status):
        if fails.pop() if fails else False:
            raise OSError("git worktree remove failed")
        await real(task, status)

    monkeypatch.setattr(world.engine, "_release_workspaces", flaky)
    await world.manager.close_task(task_id, "cancelled")
    kinds = [ev["kind"] for ev in world.core.events_for("task", task_id)]
    assert "workflow.close_failed" in kinds
    assert len(rec.live_workspaces(world.core, task_id)) == 1
    assert rec.get_workflow(world.core, wf).status == "cancelled"
    world.engine.recover()
    await world.settle()
    assert rec.live_workspaces(world.core, task_id) == []
    kinds = [ev["kind"] for ev in world.core.events_for("task", task_id)]
    assert kinds[-1] == "workflow.close_replayed"
    world.engine.recover()  # replayed once only
    await world.settle()
    kinds = [ev["kind"] for ev in world.core.events_for("task", task_id)]
    assert kinds.count("workflow.close_replayed") == 1


# --- (6) capacity waits ---------------------------------------------------------


async def test_capacity_wait_returns_waiting_and_keeps_fifo(world, run_kind):
    until = cool(world, "codex-a")
    task_id, wf, step = kind_wf(world)
    await world.advance(wf)
    assert world.step(step).state == "waiting_capacity"
    assert world.core.get_task(task_id).status == "queued"
    reason = world.engine.waiting_reason(wf)
    assert "codex-a: rate cooldown until " + f"{until:%Y-%m-%d %H:%M}Z" in reason
    assert world.engine.queued_runtime(world.core.get_task(task_id)) == "codex"
    # A manual codex task queued behind it.
    manual = world.core.create_task("manual", "app", runtime="codex", queued=True)
    through_guard: list[str] = []
    real_start_waiting = world.engine.start_waiting_step

    async def spy(t):
        through_guard.append(t.id)
        return await real_start_waiting(t)

    world.engine.start_waiting_step = spy
    started = await world.manager.pump_queue()
    assert started == []
    assert through_guard == [task_id]  # the guard is what the queue used
    out = await world.engine.start_waiting_step(world.core.get_task(task_id))
    assert out == _Waiting("codex", "account")
    assert world.step(step).state == "waiting_capacity"
    # Capacity frees: the workflow's step (first in the queue) starts first.
    with world.core.tx():
        world.core.conn.execute("UPDATE accounts SET cooldown_until = NULL")
    started = await world.manager.pump_queue()
    assert [r.task_id for r in started][:1] == [task_id]  # first in, first out
    assert world.core.get_task(manual.id).status == "queued"  # codex-a is busy
    assert world.step(step).state == "running"
    assert started[0].step_id == step


def test_the_wait_type_is_public():
    assert runs_mod.StartWaiting is _Waiting


# --- (7) closes and starts --------------------------------------------------------


def test_core_refuses_runs_and_queueing_on_closed_tasks(world):
    for status in ("done", "cancelled"):
        task = world.core.create_task(f"t {status}", "app")
        world.core.set_task_status(task.id, status)
        with pytest.raises(service_mod.TaskClosedError):
            world.core.create_run(task.id, "claude", "build", "claude-a", "/w", "")
        with pytest.raises(service_mod.TaskClosedError):
            world.core.queue_task(task.id)
        assert world.core.get_task(task.id).status == status
        assert world.core.list_runs(task_id=task.id) == []


async def test_close_during_a_start_gets_no_live_run(world, run_kind, monkeypatch):
    task_id, wf, _step = kind_wf(world)
    gate = block(monkeypatch, world.manager, "_effective_setup_bounded")
    adv = asyncio.create_task(world.engine.advance(wf))
    await spin()
    close = asyncio.create_task(world.manager.close_task(task_id, "cancelled"))
    await spin()
    assert world.core.get_task(task_id).status == "cancelled"
    gate.set()
    await asyncio.gather(adv, close)
    await world.settle()
    assert world.core.get_task(task_id).status == "cancelled"
    assert world.codex.started == []
    assert all(
        r.status in ("done", "stopped") for r in world.core.list_runs(task_id=task_id)
    )
    assert rec.get_workflow(world.core, wf).status == "cancelled"
    assert pending(world, wf) is None
    assert world.core.held_reservation(task_id) is None


async def test_close_during_a_capacity_wait_does_not_requeue(
    world, run_kind, monkeypatch
):
    cool(world, "codex-a", hours=24 * 365)
    task_id, wf, _step = kind_wf(world)
    gate = block(monkeypatch, world.manager.repo_guard, "problem")
    adv = asyncio.create_task(world.engine.advance(wf))
    await spin()
    close = asyncio.create_task(world.manager.close_task(task_id, "cancelled"))
    await spin()
    gate.set()
    await asyncio.gather(adv, close)
    await world.settle()
    assert world.core.get_task(task_id).status == "cancelled"
    assert rec.get_workflow(world.core, wf).status == "cancelled"


async def test_a_run_whose_step_closed_during_its_start_is_stopped(
    world, run_kind, monkeypatch
):
    task_id, wf, step = kind_wf(world)
    gate = block(monkeypatch, world.manager, "_effective_setup_bounded")
    adv = asyncio.create_task(world.engine.advance(wf))
    await spin()
    tr.cas_step(world.core, step, rec.OPEN_STATES, "cancelled")  # an answer closed it
    gate.set()
    await adv
    await world.settle()
    (run,) = world.core.list_runs(task_id=task_id)
    assert run.status == "stopped"


async def test_a_wait_whose_step_closed_undoes_the_queueing(
    world, run_kind, monkeypatch
):
    cool(world, "codex-a", hours=24 * 365)
    task_id, wf, step = kind_wf(world)
    gate = block(monkeypatch, world.manager.repo_guard, "problem")
    adv = asyncio.create_task(world.engine.advance(wf))
    await spin()
    with world.core.tx():  # the operator took it over meanwhile (manual)
        tr.cas_step_tx(world.core, step, rec.OPEN_STATES, "cancelled")
        tr.set_status_tx(world.core, wf, "manual", expect=("active",))
        world.core._set_task_status_tx(task_id, "draft")
    gate.set()
    await adv
    await world.settle()
    assert world.core.get_task(task_id).status == "draft"


async def test_close_stops_do_not_raise_a_failure_question(world, run_kind):
    task_id, wf, step = kind_wf(world)
    await world.advance(wf)
    run = world.run_of(step)
    await world.manager.close_task(task_id, "cancelled")
    await world.settle()
    assert world.core.get_run(run.id).status == "stopped"
    assert rec.get_workflow(world.core, wf).status == "cancelled"
    assert world.step(step).state == "cancelled"
    assert (
        world.core.conn.execute(
            "SELECT COUNT(*) FROM workflow_questions WHERE workflow_id = ?", (wf,)
        ).fetchone()[0]
        == 0
    )
    assert rec.live_workspaces(world.core, task_id) == []


async def test_an_engine_close_stops_the_live_step_run(world, run_kind):
    task_id, wf, step = kind_wf(world)
    await world.advance(wf)
    run = world.run_of(step)
    assert run.status == "running"
    world.core.set_task_status(task_id, "cancelled")  # a crash mid-close
    await world.advance(wf)
    assert rec.get_workflow(world.core, wf).status == "cancelled"
    assert world.core.get_run(run.id).status == "stopped"


async def test_an_adopted_run_with_no_live_workspace_is_asked_about(
    world, run_kind, tmp_path
):
    task_id, wf, step = kind_wf(world)
    ws = tmp_path / "not-a-workspace"
    ws.mkdir()
    launch = StepLaunch(
        step_id=step,
        persona_id=world.personas["review"],
        mode="review",
        workspace=ws,
        branch=None,
        prompt="review it",
    )
    run = await world.manager.start_step(task_id, launch)  # no CAS: "crash"
    await world.advance(wf)
    assert world.step(step).state == "failed"
    q = world.question(wf)
    assert q.kind == "failure" and q.body["error_kind"] == "internal"
    assert "retry_step" in q.body["actions"]
    assert "workspace" in q.body["detail"]
    assert world.core.get_run(run.id).status == "stopped"


# --- (8) a busy workspace -----------------------------------------------------------


async def test_busy_workspace_wait_wakes_after_the_holder_ends_done(world, run_kind):
    task_id, wf, step = kind_wf(world)
    assert world.core.claim_workspace(task_id, holder="other")
    holder = world.core.create_run(
        task_id, "codex", "review", "codex-a", "/w", "", bind_reservation=True
    )
    world.engine.busy_retry_seconds = 0.05
    await world.engine.advance(wf)
    assert world.step(step).state == "pending"
    assert "workspace busy" in world.engine.waiting_reason(wf)
    assert holder.id in world.engine.waiting_reason(wf)
    with world.core.tx():  # the holder ends inside a transaction: no notification
        world.core._set_run_status_tx(holder.id, "done", reason="output accepted")
    for _ in range(50):
        await asyncio.sleep(0.02)
        if world.step(step).state == "running":
            break
    await world.settle()
    assert world.step(step).state == "running"


async def test_world_fires_busy_timers_on_demand(world, run_kind):
    task_id, wf, step = kind_wf(world)
    assert world.core.claim_workspace(task_id, holder="other")
    await world.advance(wf)
    assert world.run_of(step) is None
    assert "workspace busy" in world.engine.waiting_reason(wf)
    world.core.release_workspace(task_id, run_id=None, reason="test")
    await world.fire_busy_timers()
    run = world.run_of(step)
    assert run is not None and run.status == "running"


# --- (9) locks ------------------------------------------------------------------------


async def test_locks_of_finished_workflows_are_dropped(world, run_kind):
    task_id, wf, _step = kind_wf(world)
    await world.engine.advance(wf)
    assert wf in world.engine._locks
    await world.manager.close_task(task_id, "cancelled")
    await world.engine.advance(wf)
    await world.settle()
    assert wf not in world.engine._locks


async def test_a_lock_with_a_waiter_is_kept(world, run_kind):
    _, wf, _step = kind_wf(world)
    async with world.engine._wf_lock(wf):
        waiter = asyncio.create_task(world.engine.advance(wf))
        await spin()
        with world.core.tx():
            tr.set_status_tx(world.core, wf, "cancelled", expect=("active",))
    world.engine._forget_lock(wf)
    assert wf in world.engine._locks  # the waiter still needs it
    await waiter
    await world.settle()
    assert wf not in world.engine._locks


# --- (10) manual tasks closed during a start ------------------------------------------


def close_during_start(world, task_id):
    """The repo guard's await is the window: the task closes inside it
    (close_task's status write), as a racing close would."""
    m, core = world.manager, world.core
    real = m.repo_guard.problem
    closed: list[str] = []

    async def problem(repo):
        if not closed:
            closed.append(task_id)
            core.set_task_status(task_id, "cancelled")
        return await real(repo)

    m.repo_guard.problem = problem


async def test_manual_close_during_queued_start_does_not_break_the_pump(world):
    core, m = world.core, world.manager
    a = core.create_task("a", "app", queued=True)
    b = core.create_task("b", "app", queued=True)
    close_during_start(world, a.id)
    started = await m.pump_queue()
    assert [r.task_id for r in started] == [b.id]
    assert core.get_task(a.id).status == "cancelled"
    assert core.list_runs(task_id=a.id) == []
    assert core.held_reservation(a.id) is None


async def test_start_or_409_maps_a_close_during_start_to_409(world):
    task = world.core.create_task("a", "app")
    close_during_start(world, task.id)
    with pytest.raises(HTTPException) as exc:
        await start_or_409(world.manager, task.id)
    assert exc.value.status_code == 409
    assert "cancelled" in exc.value.detail


async def test_orchestrator_start_reports_a_close_during_start(world):
    async def send(text):
        return None

    tools = OrchestratorTools(world.manager, send)
    task = world.core.create_task("a", "app")
    close_during_start(world, task.id)
    result = await tools._start(task.id)
    assert result.get("is_error") is True
    assert "cancelled" in result["content"][0]["text"]


@pytest.mark.parametrize("action", ["retry", "requeue"])
async def test_retry_or_requeue_of_a_closed_task_is_refused(world, action):
    core, m = world.core, world.manager
    task = core.create_task("m", "app")
    run = await m.start_task(task.id)
    m.config.settings.auto_retry_crash = False  # Pair Task 14: ask at once
    await m.failed(run.id, "crash", "boom")
    q = core.pending_question_for(run.id)
    core.set_task_status(task.id, "cancelled")
    with pytest.raises(ValueError, match="cancelled"):
        await m.answer(q.id, {"action": action}, via="api")
    assert core.get_question(q.id).status == "pending"
    assert core.get_task(task.id).status == "cancelled"


async def test_world_notifies_telegram_before_the_engine(world):
    listeners = world.manager.listeners
    assert listeners.index(world.engine.listener) == len(listeners) - 1
    assert world.engine.busy_retry_seconds >= 3600
