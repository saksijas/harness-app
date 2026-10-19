"""M4 Task 11b review findings (C1, I1, I2, M1-M9), each pinned before its fix.

Failure modes, written down before the code:
(C1) a run adopted after a crash (between `start_step` and the step's CAS)
     never gets the step's `workspace_id`, so reading its output raises
     forever and nothing is asked; an adopted run whose checkout is not a live
     workspace of the task is kept running with nothing to read from;
(I1) a broken invariant (no approved plan, no accepted plan, no start SHA)
     is raised as `Conflict` and retried silently up to 25 times, never
     asked; a `Conflict` repeated with nothing changed spins the same way;
(I2) `TaskClosedError` (a manual task closed while the pump starts it)
     escapes `pump_queue` and stops it starting an unrelated queued task;
     the same refusal is a 500 in `start_or_409` and an unhandled error in
     the orchestrator's `_start`;
(M1) answering `retry`/`requeue` on a run question of a closed task is a 500
     (TaskClosedError) instead of a readable refusal;
(M2) a lock with a waiter is dropped when its holder leaves, so a later
     advance makes a second lock and runs beside the waiter;
(M3) a workflow closed by the engine (TaskClosed) leaves its step run live;
(M4) `validate_answer` admits a cycle past the cap (only the transaction
     refuses it, with "the delivery moved on; reload");
(M5) the plan version is a count of accepted plans, so a gap repeats a
     version;
(M6) a conflicts fix-up ignores the raiser's `pushed` flag, and an
     `attempted`/`uncertain` push counts as not pushed (rebase advice on a
     branch that may be on GitHub);
(M7) a build starts in a worktree checked out on another branch;
(M8) two concurrent `_on_delivered` calls both write back to the intake;
(M9) the `world` fixture registers the Telegram stand-in after the engine
     listener (unlike app.py), fires busy re-kicks on a short real timer,
     and offers no way to fire them on demand.
"""

import asyncio
import subprocess

import pytest
from fastapi import HTTPException

from switchboard.core.store import new_id
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.web.api import start_or_409
from switchboard.workflow import engine as e
from switchboard.workflow import records, transitions
from tests import test_engine_core as tc
from tests import workflow_fixtures
from tests.test_worktrees import _ENV

world = workflow_fixtures.world
h = tc.h


async def spin():
    for _ in range(20):
        await asyncio.sleep(0)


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


# --- C1 ----------------------------------------------------------------------


async def test_an_adopted_run_with_no_live_workspace_is_asked_about(world, tmp_path):
    from switchboard.core.runs import StepLaunch

    d = world.deliver()
    ws = tmp_path / "not-a-workspace"
    ws.mkdir()
    launch = StepLaunch(
        step_id=d.first_step_id,
        persona_id=world.personas["plan"],
        mode="plan",
        workspace=ws,
        branch=None,
        prompt="plan it",
    )
    run = await world.manager.start_step(d.task_id, launch)  # no CAS: "crash"
    await world.advance(d.wf_id)
    step = world.step(d.first_step_id)
    assert step.state == "failed"
    q = world.question(d.wf_id)
    assert q.kind == "failure" and q.body["error_kind"] == "internal"
    assert "retry_step" in q.body["actions"]
    assert "workspace" in q.body["detail"]
    assert world.core.get_run(run.id).status == "stopped"


# --- I1 ----------------------------------------------------------------------


async def test_a_build_without_an_approved_plan_is_asked_at_once(world):
    d = world.deliver()
    build = transitions.close_and_next(
        world.core, d.first_step_id, "succeeded", "build"
    )
    await world.advance(d.wf_id)
    assert world.step(build).state == "failed"
    q = world.question(d.wf_id)
    assert q.kind == "failure" and q.body["error_kind"] == "internal"
    assert "approved plan" in q.body["detail"]
    assert q.body["actions"] == list(e.DEFAULT_FAILURE_ACTIONS)
    assert q.body["plan"]["retry_step"]["next"] == "build"
    assert world.claude.started == []


async def test_a_gate_without_a_plan_is_asked_at_once(world):
    d = world.deliver()
    gate = transitions.close_and_next(
        world.core, d.first_step_id, "succeeded", "plan_gate"
    )
    await world.advance(d.wf_id)
    assert world.step(gate).state == "failed"
    q = world.question(d.wf_id)
    assert q.body["error_kind"] == "internal" and "no accepted plan" in q.body["detail"]


async def test_a_conflict_that_changes_nothing_is_not_retried_silently(h):
    _task, wf, first = tc.make_wf(h)
    freeze = tc.to_freeze(h, first)

    async def always(view, step, n):
        raise transitions.Conflict("stuck")

    runner = tc.Recorder(always)
    h.engine.runners["freeze"] = runner
    await h.engine.advance(wf)
    await h.engine.settle()
    assert len(runner.calls) == 2
    assert records.get_step(h.core, freeze).state == "failed"
    q = tc.pending(h, wf)
    assert q.body["error_kind"] == "internal" and "stuck" in q.body["detail"]
    assert "retry_step" in q.body["actions"]


async def test_invariant_broken_from_a_runner_is_an_internal_question(h):
    _task, wf, first = tc.make_wf(h)
    freeze = tc.to_freeze(h, first)

    async def broken(view, step, n):
        raise e.InvariantBroken("the candidate is missing")

    runner = tc.Recorder(broken)
    h.engine.runners["freeze"] = runner
    await h.engine.advance(wf)
    await h.engine.settle()
    assert len(runner.calls) == 1
    assert records.get_step(h.core, freeze).state == "failed"
    q = tc.pending(h, wf)
    assert q.body["error_kind"] == "internal"
    assert q.body["detail"] == "the candidate is missing"


# --- I2 ----------------------------------------------------------------------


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


# --- M1 ----------------------------------------------------------------------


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


# --- M2 ----------------------------------------------------------------------


async def test_a_lock_with_a_waiter_is_kept(h):
    _task, wf, _first = tc.make_wf(h)
    async with h.engine._wf_lock(wf):
        waiter = asyncio.create_task(h.engine.advance(wf))
        await spin()
        with h.core.tx():
            transitions.set_status_tx(h.core, wf, "cancelled", expect=("active",))
    h.engine._forget_lock(wf)
    assert wf in h.engine._locks  # the waiter still needs it
    await waiter
    await h.engine.settle()
    assert wf not in h.engine._locks


# --- M3 ----------------------------------------------------------------------


async def test_an_engine_close_stops_the_live_step_run(world):
    d = world.deliver()
    await world.advance(d.wf_id)
    run = world.run_of(d.first_step_id)
    assert run.status == "running"
    world.core.set_task_status(d.task_id, "cancelled")  # a crash mid-close
    await world.advance(d.wf_id)
    assert records.get_workflow(world.core, d.wf_id).status == "cancelled"
    assert world.core.get_run(run.id).status == "stopped"


# --- M4 ----------------------------------------------------------------------


async def test_validate_answer_refuses_a_cycle_past_the_cap(h):
    _task, wf, first = tc.make_wf(h)
    with h.core.tx():
        h.core.conn.execute(
            "UPDATE workflows SET cycles_used = cycle_cap WHERE id = ?", (wf,)
        )
    await h.engine.fail_step(
        records.load_view(h.core, wf),
        records.get_step(h.core, first),
        error_kind="x",
        detail="d",
        actions=["one_more_cycle", "manual", "cancel"],
        plan={"one_more_cycle": {"next": "build", "purpose": "correction",
                                 "cycle": True}},
    )  # fmt: skip
    q = tc.pending(h, wf)
    with pytest.raises(ValueError) as exc:
        h.engine.validate_answer(q, {"action": "one_more_cycle"})
    assert "5 of 5 correction cycles" in str(exc.value)
    assert "reload" not in str(exc.value)


# --- M5 ----------------------------------------------------------------------


async def test_plan_version_follows_the_highest_version(world):
    d = world.deliver()
    await world.advance(d.wf_id)
    with world.core.tx():
        transitions.record_output_tx(
            world.core,
            wf_id=d.wf_id,
            step_id=d.first_step_id,
            run_id=None,
            kind="plan",
            schema="switchboard.plan/1",
            author="operator",
            status="accepted",
            body={"summary_plain": "old"},
            text="# old\n",
            sha256="0" * 64,
            problems=[],
            version=3,
        )
    world.agent.write_plan(d.first_step_id)
    await world.agent.finish(d.first_step_id)
    assert records.latest_plan(world.core, d.wf_id).version == 4


# --- M6 ----------------------------------------------------------------------


def add_push_op(world, d, state):
    view = world.view(d.wf_id)
    cand = world.insert_candidate(
        view, world.step(d.first_step_id), head_sha="a" * 40, tree_sha="b" * 40
    )
    now = world.core.now()
    with world.core.tx():
        world.core.conn.execute(
            "INSERT INTO publication_ops (id, workflow_id, candidate_id, kind,"
            " op_key, state, attempts, request_json, created_at, updated_at)"
            " VALUES (?, ?, ?, 'push', ?, ?, 1, '{}', ?, ?)",
            (new_id("po"), d.wf_id, cand, new_id("k"), state, now, now),
        )


@pytest.mark.parametrize("state", ["attempted", "uncertain", "succeeded"])
async def test_a_push_that_may_have_landed_counts_as_pushed(world, state):
    d = world.deliver()
    steps = world.engine.agent_steps
    assert steps._pushed(d.wf_id, {}) is False
    add_push_op(world, d, state)
    assert steps._pushed(d.wf_id, {}) is True


async def test_the_raisers_pushed_flag_wins(world):
    d = world.deliver()
    steps = world.engine.agent_steps
    assert steps._pushed(d.wf_id, {"pushed": True}) is True
    add_push_op(world, d, "succeeded")
    assert steps._pushed(d.wf_id, {"pushed": False}) is False


# --- M7 ----------------------------------------------------------------------


async def test_a_build_worktree_on_another_branch_is_refused(world):
    d = world.deliver()
    await world.advance(d.wf_id)
    world.agent.write_plan(d.first_step_id)
    await world.agent.finish(d.first_step_id)
    # A checkout left at the build path on another branch (reused as is).
    path = world.config.settings.worktree_root / "app" / d.task_id
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "feature/x", str(path),
         world.view(d.wf_id).workflow.start_sha],
        cwd=world.repo.path, check=True, capture_output=True, env=_ENV,
    )  # fmt: skip
    await world.answer(world.question(d.wf_id).id, {"action": "approve"})
    q = world.question(d.wf_id)
    assert q.kind == "failure" and q.body["error_kind"] == "start_failed"
    assert "feature/x" in q.body["detail"] and f"sb/{d.task_id}" in q.body["detail"]
    builds = [s for s in world.steps(d.wf_id) if s.kind == "build"]
    assert [s.state for s in builds] == ["failed"]
    assert world.run_of(builds[0].id) is None


# --- M8 ----------------------------------------------------------------------


class SlowSource:
    def __init__(self):
        self.calls: list[str] = []
        self.gate = asyncio.Event()

    async def on_delivered(self, task, receipt):
        self.calls.append(task.id)
        await self.gate.wait()


SOURCES: dict = {}


async def test_concurrent_on_delivered_writes_back_once(h, monkeypatch):
    src = SlowSource()
    SOURCES["conversation"] = src
    monkeypatch.setattr(e, "INTAKE_SOURCES", f"{__name__}:SOURCES")
    task, wf, _first = tc.make_wf(h)
    with h.core.tx():
        h.core.conn.execute(
            "INSERT INTO task_sources (task_id, source, external_ref, brief_json,"
            " created_at) VALUES (?, 'conversation', NULL, '{}', ?)",
            (task.id, h.core.now()),
        )
    task = h.core.get_task(task.id)
    a = asyncio.create_task(h.engine._on_delivered(wf, task, {}))
    b = asyncio.create_task(h.engine._on_delivered(wf, task, {}))
    await spin()
    src.gate.set()
    await asyncio.gather(a, b)
    assert src.calls == [task.id]
    kinds = [x["kind"] for x in h.core.events_for("workflow", wf)]
    assert kinds.count("intake.delivered") == 1


# --- M9 ----------------------------------------------------------------------


async def test_world_notifies_telegram_before_the_engine(world):
    listeners = world.manager.listeners
    assert listeners.index(world.engine.listener) == len(listeners) - 1
    assert world.engine.busy_retry_seconds >= 3600


async def test_world_fires_busy_timers_on_demand(world):
    d = world.deliver()
    assert world.core.claim_workspace(d.task_id, holder="other")
    await world.advance(d.wf_id)
    assert world.run_of(d.first_step_id) is None
    assert "workspace busy" in world.engine.waiting_reason(d.wf_id)
    world.core.release_workspace(d.task_id, run_id=None, reason="test")
    await world.fire_busy_timers()
    run = world.run_of(d.first_step_id)
    assert run is not None and run.status == "running"
