"""M5 Task 3: the executor seam in DeliveryEngine (`workflow/executors.py`,
`advance` dispatch, the public aliases, the executor choice at admission),
over M4's shared `world` (real Core + RunManager + engine, FakeRuntime, the
bare "GitHub" remote, the fake gh). A workflow is pinned to a test executor
with raw SQL (`executor = 'fake'`; `admit_tx` only admits python/langgraph)
and `EXECUTORS["fake"]` pointing at `FakeExecutor` below or at a module that
does not exist.

Failure modes, written down before the code (plan Task 3):
(1) a Python workflow behaves differently: `advance` loads an executor or
    adds anything on M4's path (the M4/M4L/M4b/M4S/M4R suites and every
    committed `m4*` artifact pin the rest);
(2) a workflow pinned to an unknown executor, to one whose module is
    missing, or to one whose startup status failed raises, writes a row,
    fails its step or runs on Python instead of waiting with the reason;
    `waiting_reason` hides that reason behind a gate's;
(3) X1: `advance` holds the workflow lock while a LangGraph workflow's
    executor runs (the graph's acting nodes take it themselves), or the lock
    an executor takes is not re-entrant for a close inside it;
(4) E29: an executor that raises leaves the workflow stuck silently (no
    failure question), raises one outside the workflow lock, or raises one
    for an executor problem (`ExecutorUnavailable` only waits);
(5) X3: a terminal LangGraph workflow loads (and invokes) its executor, or
    records its thread ended twice; `recover()` misses one or ends a live one;
(6) `choose_for_admission` picks LangGraph when the setting is python, when
    LangGraph's acceptance did not pass or never ran, or when there is no
    graph for the kind; it ever refuses;
(7) an admission choke point (dashboard and Linear deliveries through
    `start_delivery`; stack reviews through `create_stack_review(start=True)`,
    `start_stack_review` and `rerun_stack_review`) does not record the
    choice on the workflow and its `workflow.admitted` event;
(8) a draft takes the setting it was created under instead of the one at
    its start;
(9) `decide_for` differs from `_decide` (deliver and review_stack, a
    terminal workflow, a closed task).
"""

import asyncio
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from switchboard.workflow import executors, transitions
from switchboard.workflow import intake as i
from switchboard.workflow import records as rec
from switchboard.workflow.engine import _fingerprint
from switchboard.workflow.stack import intake as si
from tests import workflow_fixtures

world = workflow_fixtures.world  # the shared fixture (M4 Task 11b)
linear_world = workflow_fixtures.linear_world

FAKE = "tests.test_executors:FakeExecutor"
MISSING = "tests.no_such_executor_module:Nothing"
TABLES = (
    "tasks", "workflows", "workflow_steps", "workflow_questions", "events",
    "runs", "graph_threads",
)  # fmt: skip


class FakeExecutor:
    """A test executor. `script`: "ok" (record and return), "lock" (X1),
    "raise" (RuntimeError), "unavailable" (ExecutorUnavailable)."""

    name = "fake"
    script: ClassVar[str] = "ok"
    seen: ClassVar[list[dict[str, Any]]] = []
    made: ClassVar[int] = 0

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.stopped = False
        FakeExecutor.made += 1

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        self.stopped = True

    async def run(self, engine: Any, wf_id: str) -> None:
        me = asyncio.current_task()
        seen: dict[str, Any] = {
            "wf_id": wf_id,
            "owner": engine._owners.get(wf_id),
            "users": engine._lock_users.get(wf_id, 0),
        }
        FakeExecutor.seen.append(seen)
        if FakeExecutor.script == "raise":
            raise RuntimeError("the graph broke")
        if FakeExecutor.script == "unavailable":
            raise executors.ExecutorUnavailable("the graph saves store is closed")
        if FakeExecutor.script == "lock":
            async with engine.workflow_lock(wf_id):
                seen["inside"] = engine._owners.get(wf_id) is me
                task = engine.core.get_task(
                    rec.get_workflow(engine.core, wf_id).task_id
                )
                # a close inside an action re-enters the lock (no deadlock)
                await asyncio.wait_for(engine._close_workflow(task, "cancelled"), 5)
                seen["closed"] = True

    def describe(self, engine: Any, wf: rec.Workflow) -> dict[str, Any]:
        return {"name": "fake", "version": None}


@pytest.fixture(autouse=True)
def _fresh_fake() -> None:
    FakeExecutor.script = "ok"
    FakeExecutor.seen = []
    FakeExecutor.made = 0


def counts(core) -> dict[str, int]:
    return {
        t: core.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES
    }


def pin(world, wf_id: str, executor: str = "fake") -> None:
    world.core.conn.execute(
        "UPDATE workflows SET executor = ? WHERE id = ?", (executor, wf_id)
    )


def use_setting(world, executor: str) -> None:
    cfg = world.config
    delivery = cfg.settings.delivery.model_copy(update={"executor": executor})
    cfg.settings = cfg.settings.model_copy(update={"delivery": delivery})


def langgraph_passed(world, monkeypatch, *, passed: bool = True) -> None:
    use_setting(world, "langgraph")
    world.engine.executor_status["langgraph"] = SimpleNamespace(
        passed=passed, reason="ok" if passed else "acceptance failed"
    )
    monkeypatch.setattr(executors, "current_graph", lambda kind: f"{kind}/1")


def spy_kicks(world) -> list[str]:
    kicked: list[str] = []
    world.engine.kick = kicked.append  # type: ignore[method-assign]
    return kicked


def admitted_event(world, wf_id: str) -> dict:
    (ev,) = [
        e for e in world.core.events_for("workflow", wf_id)
        if e["kind"] == "workflow.admitted"
    ]  # fmt: skip
    return ev


def assert_choice(world, wf_id: str, executor: str, version, reason: str) -> None:
    wf = rec.get_workflow(world.core, wf_id)
    assert (wf.executor, wf.executor_version) == (executor, version)
    ev = admitted_event(world, wf_id)
    assert (ev["executor"], ev["executor_version"], ev["executor_reason"]) == (
        executor,
        version,
        reason,
    )


def lg_delivery(world, *, status: str | None = None, thread: bool = True) -> str:
    """A deliver workflow admitted on langgraph (deliver/1) with its thread;
    `status` set by raw SQL (a terminal one)."""
    task = world.core.create_task("LG", "app", mode="code", workflow="deliver")
    wf = transitions.create_workflow(
        world.core, task_id=task.id, personas=dict(world.personas), cycle_cap=5,
        branch=f"sb/{task.id}", base_ref="main", repo_slug="octo/app",
    )  # fmt: skip
    transitions.admit(
        world.core, wf, by="operator", via="api", start_sha=world.remote_main(),
        message_id=None, executor="langgraph", executor_version="deliver/1",
        executor_reason="setting",
    )  # fmt: skip
    if thread:
        transitions.ensure_graph_thread(world.core, wf, graph="deliver/1")
    if status is not None:
        world.core.conn.execute(
            "UPDATE workflows SET status = ? WHERE id = ?", (status, wf)
        )
    return wf


def ended(world, wf_id: str) -> list[dict]:
    return [
        e for e in world.core.events_for("workflow", wf_id)
        if e["kind"] == "graph.thread_ended"
    ]  # fmt: skip


async def planned(world):
    d = world.deliver()
    await world.advance(d.wf_id)
    world.agent.write_plan(d.first_step_id)
    await world.agent.finish(d.first_step_id)
    assert world.question(d.wf_id) is not None  # the plan gate
    return d


# --- (1) the Python path ----------------------------------------------------


async def test_a_python_workflow_loads_no_executor(world):
    d = world.deliver()
    await world.advance(d.wf_id)
    assert world.engine._executors == {}
    step = world.open_step(d.wf_id)
    assert step.kind == "plan" and world.run_of(step.id) is not None
    assert world.engine._executor_waits == {}


async def test_python_executor_runs_m4s_loop(world):
    d = world.deliver()
    ex = world.engine.executor_for(rec.get_workflow(world.core, d.wf_id))
    assert isinstance(ex, executors.PythonExecutor) and ex.name == "python"
    assert world.engine.executor_for(rec.get_workflow(world.core, d.wf_id)) is ex
    assert ex.describe(world.engine, None) == {"name": "python", "version": None}
    await ex.run(world.engine, d.wf_id)
    await world.settle()
    step = world.open_step(d.wf_id)
    assert step.kind == "plan" and world.run_of(step.id) is not None


# --- (2) an executor problem waits ------------------------------------------


@pytest.mark.parametrize("problem", ["unknown", "missing_module", "status_failed"])
async def test_an_executor_problem_waits_with_its_reason(world, monkeypatch, problem):
    d = await planned(world)
    gate_reason = world.engine.waiting_reason(d.wf_id)
    gate = world.question(d.wf_id)
    steps = [(s.id, s.state) for s in world.steps(d.wf_id)]
    pin(world, d.wf_id)
    if problem == "missing_module":
        monkeypatch.setitem(executors.EXECUTORS, "fake", MISSING)
    elif problem == "status_failed":
        monkeypatch.setitem(executors.EXECUTORS, "fake", FAKE)
        world.engine.executor_status["fake"] = SimpleNamespace(
            passed=False, reason="acceptance failed: no saves file"
        )
    before = counts(world.core)
    await world.advance(d.wf_id)  # raises nothing
    assert counts(world.core) == before, "an executor problem wrote a row"
    assert [(s.id, s.state) for s in world.steps(d.wf_id)] == steps
    assert world.question(d.wf_id).id == gate.id
    assert FakeExecutor.seen == []
    assert world.engine._executor_waits == {d.wf_id: "fake"}
    why = world.engine._waiting[d.wf_id]
    expected = {
        "unknown": "unknown executor 'fake'",
        "missing_module": "the fake executor is not available in this daemon",
        # M5 final fix B: the reason said once (P2-3)
        "status_failed": "the fake executor is unavailable: acceptance failed",
        # end M5 final fix B
    }[problem]
    assert expected in why
    # at a gate, the executor problem is the reason shown
    assert world.engine.waiting_reason(d.wf_id) == why != gate_reason


async def test_a_langgraph_workflow_is_never_run_by_python(world, monkeypatch):
    monkeypatch.setitem(executors.EXECUTORS, "langgraph", MISSING)
    wf = lg_delivery(world)
    step = world.open_step(wf)
    await world.advance(wf)
    assert world.open_step(wf) == step and world.run_of(step.id) is None
    assert world.engine._executor_waits == {wf: "langgraph"}
    assert "langgraph executor is not available" in world.engine.waiting_reason(wf)


# --- (3) X1 -------------------------------------------------------------------


async def test_x1_advance_holds_no_lock_while_the_executor_runs(world, monkeypatch):
    monkeypatch.setitem(executors.EXECUTORS, "fake", FAKE)
    FakeExecutor.script = "lock"
    d = world.deliver()
    pin(world, d.wf_id)
    await world.advance(d.wf_id)
    (seen,) = FakeExecutor.seen
    assert seen["owner"] is None and seen["users"] == 0
    assert seen["inside"] is True and seen["closed"] is True
    assert rec.get_workflow(world.core, d.wf_id).status == "cancelled"
    assert world.engine._owners.get(d.wf_id) is None
    assert world.engine._executor_waits == {}
    await world.engine.stop()
    assert world.engine._executors["fake"].stopped  # stop() closes executors


# --- (4) E29 ------------------------------------------------------------------


async def test_e29_an_executor_error_is_a_failure_question_under_the_lock(
    world, monkeypatch
):
    monkeypatch.setitem(executors.EXECUTORS, "fake", FAKE)
    FakeExecutor.script = "raise"
    d = world.deliver()
    pin(world, d.wf_id)
    locked: list[bool] = []
    fail_step = world.engine.fail_step

    async def spy(view, step, **kw):
        locked.append(
            world.engine._owners.get(view.workflow.id) is asyncio.current_task()
        )
        await fail_step(view, step, **kw)

    monkeypatch.setattr(world.engine, "fail_step", spy)
    await world.advance(d.wf_id)
    assert locked == [True]
    q = world.question(d.wf_id)
    assert q is not None and q.kind == "failure" and q.step_id == d.first_step_id
    assert q.body["error_kind"] == "internal"
    assert "the graph broke" in q.body["detail"]
    assert world.engine._executor_waits == {}
    # a second advance raises no second question
    await world.advance(d.wf_id)
    assert world.question(d.wf_id).id == q.id


async def test_e29_an_unavailable_executor_only_waits(world, monkeypatch):
    monkeypatch.setitem(executors.EXECUTORS, "fake", FAKE)
    FakeExecutor.script = "unavailable"
    d = world.deliver()
    pin(world, d.wf_id)
    step = world.open_step(d.wf_id)
    before = counts(world.core)
    await world.advance(d.wf_id)
    assert counts(world.core) == before
    assert world.question(d.wf_id) is None and world.open_step(d.wf_id) == step
    assert world.engine._executor_waits == {d.wf_id: "fake"}
    assert world.engine.waiting_reason(d.wf_id) == "the graph saves store is closed"
    # once the executor runs again, the workflow is no longer parked on it
    FakeExecutor.script = "ok"
    await world.advance(d.wf_id)
    assert world.engine._executor_waits == {}
    assert len(FakeExecutor.seen) == 2 and FakeExecutor.made == 1


# --- (5) X3 -------------------------------------------------------------------


async def test_x3_advance_ends_a_terminal_threads_once_without_the_executor(
    world, monkeypatch
):
    monkeypatch.setitem(executors.EXECUTORS, "langgraph", FAKE)
    world.engine.executor_status["langgraph"] = SimpleNamespace(
        passed=False, reason="never consulted"
    )
    wf = lg_delivery(world, status="manual")
    await world.advance(wf)
    await world.advance(wf)
    thread = rec.graph_thread(world.core, wf)
    assert thread.position["node"] == "__end__"
    assert thread.position["reason"] == "manual"
    (ev,) = ended(world, wf)
    assert ev["by"] == "core" and ev["reason"] == "manual"
    assert world.engine._executors == {} and FakeExecutor.made == 0
    assert world.engine._executor_waits == {}


async def test_x3_recover_ends_every_terminal_langgraph_thread_once(world, monkeypatch):
    monkeypatch.setitem(executors.EXECUTORS, "langgraph", FAKE)
    done = [lg_delivery(world, status="manual") for _ in range(2)]
    no_thread = lg_delivery(world, status="manual", thread=False)
    live = lg_delivery(world)
    python = world.deliver().wf_id
    world.core.conn.execute(
        "UPDATE workflows SET status = 'manual' WHERE id = ?", (python,)
    )
    transitions.end_graph_thread(world.core, done[1], reason="manual")  # ended
    for _ in range(2):
        world.engine.recover()
        await world.settle()
    assert [len(ended(world, wf)) for wf in done] == [1, 1]
    assert (
        ended(world, no_thread) == []
        and rec.graph_thread(world.core, no_thread) is None
    )
    assert ended(world, live) == []
    assert rec.graph_thread(world.core, live).position.get("node") != "__end__"
    assert ended(world, python) == []
    # the live one was kicked onto its executor (no lock, no Python run)
    assert {s["wf_id"] for s in FakeExecutor.seen} == {live}


# --- (6) the choice at admission --------------------------------------------


def test_choice_python_setting(world):
    use_setting(world, "python")
    world.engine.executor_status["langgraph"] = SimpleNamespace(passed=True, reason="")
    got = executors.choose_for_admission(world.engine, "deliver")
    assert got == executors.ExecutorChoice("python", None, "setting")


@pytest.mark.parametrize(
    ("status", "why"),
    [
        (None, "langgraph unavailable: not started"),
        (
            SimpleNamespace(passed=False, reason="licence"),
            "langgraph unavailable: licence",
        ),
    ],
)
def test_choice_langgraph_not_passed_falls_back_to_python(world, status, why):
    use_setting(world, "langgraph")
    if status is not None:
        world.engine.executor_status["langgraph"] = status
    got = executors.choose_for_admission(world.engine, "deliver")
    assert got == executors.ExecutorChoice("python", None, why)


@pytest.mark.parametrize("kind", ["deliver", "review_stack"])
def test_choice_langgraph_passed(world, monkeypatch, kind):
    langgraph_passed(world, monkeypatch)
    got = executors.choose_for_admission(world.engine, kind)
    assert got == executors.ExecutorChoice("langgraph", f"{kind}/1", "setting")


def test_choice_langgraph_without_a_graph_for_the_kind(world, monkeypatch):
    langgraph_passed(world, monkeypatch)
    monkeypatch.setattr(executors, "current_graph", lambda kind: None)
    got = executors.choose_for_admission(world.engine, "deliver")
    assert got == executors.ExecutorChoice(
        "python", None, "langgraph has no graph for deliver"
    )


# --- (7) and (8) every admission choke point records the choice --------------


async def admit(world, *, start: bool):
    return await i.admit_delivery(
        world.engine, i.FormSource().capture(
            title="t", repo="app", body="b", now=world.clock()
        ),
        personas=i.DeliveryPersonas(), admitted_by="operator", via="api",
        start=start,
    )  # fmt: skip


async def test_dashboard_delivery_records_the_python_choice(world):
    world.admittable()
    kicked = spy_kicks(world)
    got = await admit(world, start=True)
    assert got.started
    assert_choice(world, got.workflow_id, "python", None, "setting")
    assert kicked == [got.workflow_id]


async def test_dashboard_delivery_records_the_langgraph_choice(world, monkeypatch):
    world.admittable()
    kicked = spy_kicks(world)
    langgraph_passed(world, monkeypatch)
    got = await admit(world, start=True)
    assert got.started
    assert_choice(world, got.workflow_id, "langgraph", "deliver/1", "setting")
    assert kicked == [got.workflow_id]


async def test_a_draft_takes_the_setting_at_its_start(world, monkeypatch):
    world.admittable()
    spy_kicks(world)
    got = await admit(world, start=False)
    assert rec.get_workflow(world.core, got.workflow_id).status == "draft"
    langgraph_passed(world, monkeypatch)
    await i.start_delivery(world.engine, got.task.id, by="operator", via="api")
    assert_choice(world, got.workflow_id, "langgraph", "deliver/1", "setting")


async def test_a_refused_langgraph_choice_is_recorded_with_its_reason(
    world, monkeypatch
):
    world.admittable()
    spy_kicks(world)
    langgraph_passed(world, monkeypatch, passed=False)
    got = await admit(world, start=True)
    assert got.started  # never a refusal
    assert_choice(
        world,
        got.workflow_id,
        "python",
        None,
        "langgraph unavailable: acceptance failed",
    )


async def test_linear_delivery_records_the_choice(linear_world, monkeypatch):
    w = linear_world
    spy_kicks(w.w)
    langgraph_passed(w.w, monkeypatch)
    issue = w.issue("Refuse queueing", labelled_by="me")
    await w.poll()
    row = w.row(issue.id)
    assert row.intake == "admitted"
    wf = rec.workflow_for_task(w.core, row.task_id)
    assert_choice(w.w, wf.id, "langgraph", "deliver/1", "setting")


def stack_urls() -> list[str]:
    return [f"https://github.com/octo/app/pull/{n}" for n in (11, 12, 13)]


async def test_stack_reviews_record_the_choice(world, monkeypatch):
    workflow_fixtures.StackWorld(world)
    kicked = spy_kicks(world)
    # a draft created under python, started under langgraph (8)
    draft = await si.create_stack_review(
        world.engine, stack_urls(), by="operator", via="api", start=False
    )
    langgraph_passed(world, monkeypatch)
    started = await si.start_stack_review(
        world.engine, draft.review_id, by="operator", via="api"
    )
    assert_choice(world, started.workflow_id, "langgraph", "review_stack/1", "setting")
    world.core.conn.execute(
        "UPDATE workflows SET status = 'completed' WHERE id = ?", (started.workflow_id,)
    )
    rerun = await si.rerun_stack_review(
        world.engine, draft.review_id, by="operator", via="api"
    )
    assert rerun.workflow_id != started.workflow_id
    assert_choice(world, rerun.workflow_id, "langgraph", "review_stack/1", "setting")
    use_setting(world, "python")
    created = await si.create_stack_review(
        world.engine, stack_urls(), by="operator", via="api", start=True
    )
    assert_choice(world, created.workflow_id, "python", None, "setting")
    langgraph_passed(world, monkeypatch)
    world.core.conn.execute(
        "UPDATE workflows SET status = 'completed' WHERE id = ?", (created.workflow_id,)
    )
    created2 = await si.create_stack_review(
        world.engine, stack_urls(), by="operator", via="api", start=True
    )
    assert_choice(world, created2.workflow_id, "langgraph", "review_stack/1", "setting")
    assert kicked == [
        started.workflow_id, rerun.workflow_id, created.workflow_id,
        created2.workflow_id,
    ]  # fmt: skip


# --- (9) the public aliases -------------------------------------------------


def _close_task(world, task_id: str) -> None:
    world.core.conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))


def _set_status(world, wf_id: str, status: str) -> None:
    world.core.conn.execute(
        "UPDATE workflows SET status = ? WHERE id = ?", (status, wf_id)
    )


def _same(world, wf_id: str) -> Any:
    view = world.view(wf_id)
    engine = world.engine
    got = engine.decide_for(view)
    assert got == engine._decide(view)
    assert engine.fingerprint(view) == _fingerprint(view, engine._live_workspaces(view))
    return got


def test_decide_for_is_decide_for_deliver(world):
    from switchboard.workflow.engine import StartAgentStep, TaskClosed, Wait

    d = world.deliver()
    assert isinstance(_same(world, d.wf_id), StartAgentStep)
    _close_task(world, d.task_id)
    assert _same(world, d.wf_id) == TaskClosed("done")
    _set_status(world, d.wf_id, "manual")
    assert isinstance(_same(world, d.wf_id), Wait)


def test_decide_for_is_decide_for_review_stack(world):
    from switchboard.workflow.engine import TaskClosed, Wait

    sw = workflow_fixtures.StackWorld(world)
    adm = sw.admit()
    _same(world, adm.wf_id)
    _close_task(world, adm.task_id)
    assert _same(world, adm.wf_id) == TaskClosed("done")
    _set_status(world, adm.wf_id, "completed")
    assert _same(world, adm.wf_id) == Wait("completed")


async def test_workflow_lock_is_the_reentrant_workflow_lock(world):
    d = world.deliver()
    engine = world.engine
    async with engine.workflow_lock(d.wf_id):
        assert engine._owners.get(d.wf_id) is asyncio.current_task()
        async with engine._wf_lock(d.wf_id):  # re-entered, no deadlock
            pass
    assert engine._owners.get(d.wf_id) is None
