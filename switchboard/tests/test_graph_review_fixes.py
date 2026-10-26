"""M5 engine wave review (Tasks 3, 7 and 8): the five findings, over M4's
shared ``world`` with the LangGraph executor started (``test_graph_executor``'s
``lg`` fixture: a real graph saves file, acceptance passed). The first test of
each finding is the review's probe, copied as it was given. 031 Task 14:
Deliver went with B, so the workflows are real stack reviews
(review_stack/1); a PR's review stands for Deliver's plan run, and the next
PR's review for its plan gate.

Failure modes, written down before the code:

Finding 1 (S1: the workflow id comes from the save)
1a. a node, ``await_outcome`` or the router takes the workflow id from graph
    state, so a save naming workflow B makes A's invocation decide, lock,
    perform or park for B (here: B's Python-pinned step is started);
1b. a save whose ``workflow_id`` label names another workflow is resumed or
    replayed instead of being superseded by a new generation that starts
    from Core (its rows deleted, or A stalls);
1c. a node or the router called without the executor's config quietly falls
    back to the state's id instead of failing.

Finding 2 (E29 liveness: a brief graph-saves error)
2a. a one-off store error leaves the workflow parked until an unrelated kick
    or a restart: the tick re-kicks only a changed executor;
2b. the tick kicks while the store probe still fails;
2c. the tick starts more than one retry per workflow (a second tick, or a
    second call, while one retry is still in flight);
2d. an ``ExecutorNotBuilt``/``KindNotBuilt`` wait or a failed acceptance (no
    store at all) is retried, or the T18 repair re-kick changes.

Finding 3 (pinning: the repair lands mid-invocation)
3a. an acting node performs for a workflow Core now pins to Python;
3b. a kick that read "langgraph" before the repair invokes the graph after it;
3c. the repaired workflow is left unkicked (nothing hands it to Python).

Finding 4 (X2: the busy-wait deviation grows the saves file)
4a. a parked "workspace busy" hold is resumed by every busy timer while the
    holder still holds it (a node execution and two saves per 5 s);
4b. finding that out writes something (a claim, a step move, an event);
4c. the busy timer is not re-armed when the kick does not resume, so the
    holder's release is never seen;
4d. the workflow does not resume and start its step once the holder releases
    (T8, T13 X2a).

Finding 5 (boot work grows forever)
5a. ``recover()`` calls ``end_graph_thread`` (a transaction) for a terminal
    LangGraph workflow whose thread is already at ``__end__``;
5b. ``recover()`` misses a terminal thread that is not ended yet.
"""

# M5 wave review fix

import asyncio
import sqlite3

import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from switchboard.workflow import records, transitions
from switchboard.workflow.graph import build, saves
from switchboard.workflow.graph.spec import STACK_V1, START
from tests import test_graph_executor, workflow_fixtures
from tests.test_executors import ended, lg_workflow
from tests.test_graph_executor import (
    counts,
    ex_of,
    failed_steps,
    lg_stack,
    n_saves,
    py_stack,
    reviewed,
    runs_of_step,
    spy_graph,
    thread,
    use_setting,
)

world = workflow_fixtures.world
lg = test_graph_executor.lg  # the world with LangGraph started (Task 8)
saves_aget_tuple = AsyncSqliteSaver.aget_tuple  # the real one, for restoring


def moved_on(w, d) -> None:
    """The workflow went on from Core: PR 12's review is running."""
    nxt = w.open_step(d.wf_id)
    assert nxt is not None and nxt.kind == "review_pr", nxt
    assert nxt.input["position"] == 2 and nxt.state == "running"
    assert len(runs_of_step(w, nxt.id)) == 1


def _cfg(wf_id: str) -> dict:
    return {"configurable": {"thread_id": wf_id, "workflow_id": wf_id}}


# --- finding 1 -----------------------------------------------------------------


def _tamper_workflow_id(path, thread_id: str, other: str) -> None:
    serde = saves.strict_serde()
    with sqlite3.connect(path) as conn:
        cid, typ, blob = conn.execute(
            "SELECT checkpoint_id, type, checkpoint FROM checkpoints"
            " WHERE thread_id = ? ORDER BY checkpoint_id DESC LIMIT 1",
            (thread_id,),
        ).fetchone()
        cp = serde.loads_typed((typ, blob))
        assert cp["channel_values"]["workflow_id"] == thread_id
        cp["channel_values"]["workflow_id"] = other
        typ2, blob2 = serde.dumps_typed(cp)
        conn.execute(
            "UPDATE checkpoints SET type = ?, checkpoint = ? WHERE checkpoint_id = ?",
            (typ2, blob2, cid),
        )


def _rows(path, thread_id: str) -> int:
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", (thread_id,)
        ).fetchone()[0]


async def test_a_tampered_workflow_id_never_acts_on_another_workflow(lg):
    """The review's probe (1a)."""
    w = lg
    a = lg_stack(w, prs=(11, 12))
    b = py_stack(w, prs=(13,))  # never advanced: no run
    assert (
        w.core.conn.execute(
            "SELECT executor FROM workflows WHERE id = ?", (b.wf_id,)
        ).fetchone()[0]
        == "python"
    )
    await w.advance(a.wf_id)  # A's review run starts; A's thread parks
    assert len(runs_of_step(w, a.first_step_id)) == 1
    _tamper_workflow_id(saves.saves_path(w.config.settings), a.wf_id, b.wf_id)
    await reviewed(w, a.first_step_id)  # run_idle kicks A
    await w.settle()
    # B is Python-pinned and was never advanced: no graph may start its step.
    assert runs_of_step(w, b.first_step_id) == [], "A's graph started B's step"


async def test_a_save_naming_another_workflow_starts_a_new_generation(lg):
    """1b: the label is checked against the invoked thread's workflow; a
    mismatch is an unreadable save (E6): a new generation, rows kept."""
    w = lg
    a = lg_stack(w, prs=(11, 12))
    b = lg_stack(w, prs=(13,))  # never advanced
    await w.advance(a.wf_id)
    path = saves.saves_path(w.config.settings)
    old_rows = _rows(path, a.wf_id)
    _tamper_workflow_id(path, a.wf_id, b.wf_id)
    await reviewed(w, a.first_step_id)
    await w.settle()
    t = thread(w, a.wf_id)
    assert (t.generation, t.thread_id) == (2, f"{a.wf_id}:g2")
    (reset,) = [
        e for e in w.core.events_for("workflow", a.wf_id)
        if e["kind"] == "graph.thread_reset"
    ]  # fmt: skip
    assert reset["old_thread_id"] == a.wf_id and b.wf_id in reset["error"]
    assert _rows(path, a.wf_id) == old_rows  # nothing deleted
    moved_on(w, a)  # A went on from Core
    assert t.position["node"] == "await_outcome"
    assert failed_steps(w, a.wf_id) == []
    # B: untouched (no thread, no run, its step still pending)
    assert thread(w, b.wf_id) is None
    assert runs_of_step(w, b.first_step_id) == []
    assert w.step(b.first_step_id).state == "pending"


async def test_nodes_and_the_router_read_the_workflow_from_the_config(lg):
    """1a, 1c: the state's id is a label only."""
    w = lg
    a = lg_stack(w, prs=(11,))  # A's review running
    b = lg_stack(w, prs=(12,))  # B's review pending
    await w.advance(a.wf_id)  # A waits on its run; B would start its review
    eng, ex = w.engine, ex_of(w)
    route = build._router(STACK_V1, eng, ex.progress)
    state = {"workflow_id": b.wf_id, "last_node": START}
    assert await route(state, _cfg(a.wf_id)) == "await_outcome"  # A's, not B's
    node = build._acting_node(STACK_V1, eng, ex.progress, "review_pr")
    assert await node(state, _cfg(a.wf_id)) == {"last_node": "review_pr"}
    assert runs_of_step(w, b.first_step_id) == []  # B's review never started
    with pytest.raises(KeyError):  # no executor config: a bug, never the state
        await node(state, {"configurable": {"thread_id": b.wf_id}})
    with pytest.raises(KeyError):
        await route(state, {"configurable": {}})
    assert runs_of_step(w, b.first_step_id) == []
    assert w.step(b.first_step_id).state == "pending"


# --- finding 2 -----------------------------------------------------------------


async def test_a_transient_store_error_is_retried_by_the_tick(lg, monkeypatch):
    """The review's probe (2a)."""
    w = lg
    d = lg_stack(w, prs=(11, 12))
    await w.advance(d.wf_id)  # PR 11's review is running; the thread parks
    real = AsyncSqliteSaver.aget_tuple
    failures = [1]

    async def flaky(self, *a, **k):
        if failures[0]:
            failures[0] -= 1
            raise sqlite3.OperationalError("database is locked")
        return await real(self, *a, **k)

    monkeypatch.setattr(AsyncSqliteSaver, "aget_tuple", flaky)
    await reviewed(w, d.first_step_id)  # run_idle: the kick meets the error
    await w.settle()
    assert w.engine.waiting_reason(d.wf_id).startswith("graph saves unavailable")
    for _ in range(3):  # three daemon ticks, the store healthy again
        w.engine.rekick_executor_waits()
        await w.settle()
    assert w.open_step(d.wf_id).input["position"] == 2, "stranded: " + str(
        w.engine.waiting_reason(d.wf_id)
    )


async def _parked_on_the_store(w, d, monkeypatch) -> None:
    """PR 11's review ended while every save read fails: parked (E29)."""
    await w.advance(d.wf_id)

    async def broken(self, *a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(AsyncSqliteSaver, "aget_tuple", broken)
    await reviewed(w, d.first_step_id)
    await w.settle()
    assert w.engine.waiting_reason(d.wf_id).startswith("graph saves unavailable")
    assert w.engine._executor_waits == {d.wf_id: "langgraph"}


async def test_the_tick_does_not_kick_while_the_store_probe_fails(lg, monkeypatch):
    """2b: no kick while `_store_alive()` fails; one once it passes."""
    w = lg
    d = lg_stack(w, prs=(11, 12))
    await _parked_on_the_store(w, d, monkeypatch)
    ex = ex_of(w)
    alive = [False]
    runs: list[str] = []
    real_run = ex._run

    async def store_alive() -> bool:
        return alive[0]

    async def counted(engine, wf_id):
        runs.append(wf_id)
        await real_run(engine, wf_id)

    monkeypatch.setattr(ex, "_store_alive", store_alive)
    monkeypatch.setattr(ex, "_run", counted)
    for _ in range(3):
        assert w.engine.rekick_executor_waits() == []  # nothing changed executor
        await w.settle()
    assert runs == []
    assert w.engine._executor_waits == {d.wf_id: "langgraph"}
    assert w.question(d.wf_id) is None
    monkeypatch.setattr(AsyncSqliteSaver, "aget_tuple", saves_aget_tuple)
    alive[0] = True
    w.engine.rekick_executor_waits()
    await w.settle()
    assert runs == [d.wf_id]
    moved_on(w, d)
    assert w.engine._executor_waits == {}
    w.engine.rekick_executor_waits()  # no longer parked: nothing to retry
    await w.settle()
    assert runs == [d.wf_id]


async def test_the_tick_starts_one_retry_per_workflow(lg, monkeypatch):
    """2c: a retry in flight is not doubled by a second call or tick."""
    w = lg
    d = lg_stack(w, prs=(11, 12))
    await _parked_on_the_store(w, d, monkeypatch)
    ex = ex_of(w)
    gate = asyncio.Event()
    probes: list[int] = []
    runs: list[str] = []
    real_run = ex._run

    async def store_alive() -> bool:
        probes.append(1)
        await gate.wait()
        return True

    async def counted(engine, wf_id):
        runs.append(wf_id)
        await real_run(engine, wf_id)

    monkeypatch.setattr(ex, "_store_alive", store_alive)
    monkeypatch.setattr(ex, "_run", counted)
    monkeypatch.setattr(AsyncSqliteSaver, "aget_tuple", saves_aget_tuple)
    for _ in range(3):
        w.engine.rekick_executor_waits()
        await asyncio.sleep(0)
    assert len(probes) == 1
    gate.set()
    await w.settle()
    assert runs == [d.wf_id]
    moved_on(w, d)


async def test_a_failed_acceptance_wait_is_not_retried_by_the_store_check(world):
    """2d: a wait with no store to probe stays parked until the repair."""
    w = world
    d = lg_stack(w)
    use_setting(w, "langgraph")
    await w.engine.start_executors(env={"LANGSMITH_TRACING": "true"})
    assert not w.engine.executor_status["langgraph"].passed
    await w.advance(d.wf_id)
    assert w.engine._executor_waits == {d.wf_id: "langgraph"}
    for _ in range(3):
        assert w.engine.rekick_executor_waits() == []
        await w.settle()
    assert w.step(d.first_step_id).state == "pending"
    assert w.engine._executor_waits == {d.wf_id: "langgraph"}


# --- finding 3 -----------------------------------------------------------------


async def test_no_graph_action_after_the_repair_to_python(lg, monkeypatch):
    """The review's probe (3a), then 3c: Python takes the workflow on."""
    w = lg
    d = lg_stack(w, prs=(11, 12))
    await w.advance(d.wf_id)  # PR 11's review running; thread parked
    eng = w.engine
    real = eng.perform
    after_repair: list[str] = []

    async def perform(view, action):
        wf = records.get_workflow(w.core, view.workflow.id)
        if wf.executor == "python":
            after_repair.append(type(action).__name__)
        await real(view, action)
        if type(action).__name__ == "ReadOutput" and wf.executor == "langgraph":
            transitions.set_executor(w.core, d.wf_id, to="python", by="operator")

    monkeypatch.setattr(eng, "perform", perform)
    await reviewed(w, d.first_step_id)
    await w.settle()
    assert after_repair == [], f"graph acted on a python workflow: {after_repair}"
    # 3c: handed to Python, which started PR 12's review
    moved_on(w, d)
    assert records.get_workflow(w.core, d.wf_id).executor == "python"
    assert failed_steps(w, d.wf_id) == []


async def test_a_kick_after_the_repair_never_invokes_the_graph(lg):
    """3b, 3c: an invocation that starts after the repair returns at once and
    hands the workflow to Python."""
    w = lg
    d = lg_stack(w, prs=(11, 12))
    await w.advance(d.wf_id)
    spy = spy_graph(w)
    before_saves = await n_saves(w, d.wf_id)
    before_thread = thread(w, d.wf_id)
    transitions.set_executor(w.core, d.wf_id, to="python", by="operator")
    # a kick that read "langgraph" before the repair, now reaching the graph
    await ex_of(w).run(w.engine, d.wf_id)
    await w.settle()
    assert spy.inputs == []
    assert await n_saves(w, d.wf_id) == before_saves
    assert thread(w, d.wf_id) == before_thread
    await reviewed(w, d.first_step_id)  # Python's path now
    moved_on(w, d)
    assert spy.inputs == []
    assert len(runs_of_step(w, d.first_step_id)) == 1


# --- finding 4 -----------------------------------------------------------------


async def test_a_busy_hold_resumes_only_once_the_workspace_is_free(lg):
    w = lg
    d = lg_stack(w)
    assert w.core.claim_workspace(d.task_id, holder="test")
    await w.advance(d.wf_id)  # the start meets the busy workspace: a hold
    pause = thread(w, d.wf_id).position["interrupt"]
    assert pause["key"][0] == "hold" and "workspace busy" in pause["reason"]
    assert d.wf_id in w.engine._busy_timers
    spy = spy_graph(w)
    saves_before, rows_before = await n_saves(w, d.wf_id), counts(w.core)
    for _ in range(3):  # 4a, 4b: the timers fire while the holder holds
        await w.fire_busy_timers()
        assert spy.inputs == []
        assert d.wf_id in w.engine._busy_timers  # 4c: re-armed
        assert "workspace busy" in w.engine.waiting_reason(d.wf_id)
    assert await n_saves(w, d.wf_id) == saves_before
    assert counts(w.core) == rows_before
    assert w.step(d.first_step_id).state == "pending"
    # 4d: the holder releases; the next timer resumes once and starts the step
    assert w.core.release_workspace(d.task_id, run_id=None, reason="test")
    await w.fire_busy_timers()
    assert len(spy.inputs) == 1 and isinstance(spy.inputs[0], Command)
    assert w.step(d.first_step_id).state == "running"
    assert len(runs_of_step(w, d.first_step_id)) == 1
    assert failed_steps(w, d.wf_id) == [] and w.question(d.wf_id) is None
    assert d.wf_id not in w.engine._busy_timers


# --- finding 5 -----------------------------------------------------------------


async def test_recover_ends_only_threads_not_yet_ended(world, monkeypatch):
    w = world
    done = lg_workflow(w, status="manual")
    open_ = lg_workflow(w, status="cancelled")
    transitions.end_graph_thread(w.core, done, reason="manual")  # already ended
    calls: list[str] = []
    real = transitions.end_graph_thread

    def spy(core, wf_id, **kw):
        calls.append(wf_id)
        return real(core, wf_id, **kw)

    monkeypatch.setattr(transitions, "end_graph_thread", spy)
    w.engine.recover()
    await w.settle()
    assert calls == [open_]  # 5a, 5b
    assert [len(ended(w, wf)) for wf in (done, open_)] == [1, 1]
    calls.clear()
    for _ in range(2):  # later boots: no thread to end, no transaction
        w.engine.recover()
        await w.settle()
    assert calls == []
    assert records.graph_thread(w.core, open_).position["reason"] == "cancelled"


# end M5 wave review fix
