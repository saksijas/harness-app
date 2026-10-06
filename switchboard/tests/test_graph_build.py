"""The compiled graphs (M5 spec §2, revision X1-X4; Task 7).

Each test drives ``build.compile_graph`` (or one of its node factories) with a
``ScriptedEngine``: a real Core holding one workflow, a scripted ``decide_for``,
a ``perform`` that records the call and applies scripted row changes through
``transitions``, and the engine's own re-entrant ``_wf_lock``. Saves go to an
in-memory saver with Task 4's strict serializer.

Failure modes (written before the code; each is pinned by a test below):
3. a node function or the router is synchronous (LangGraph would run it in a
   worker thread, beside Core's connection);
4. a node whose action belongs to another node acts anyway, or touches the
   waiting reason;
5. a ``Conflict`` once does not re-decide; a second ``Conflict`` on the same
   mark in one invocation does not raise the failure question, or raises it
   twice, or (when that question changes nothing) loops to the recursion
   limit; another ``Exception`` escapes into LangGraph or is asked twice; a
   ``BaseException`` is swallowed (a crash must leave the node pending and the
   workflow lock released);
6. ``await_outcome`` interrupts with nothing to wait for, with a payload that is
   not ids only, or for a terminal workflow (X3: the router ends the thread);
   it has a side effect before ``interrupt()``;
7. the router follows the declared edges instead of Core, records no
   ``graph.diverged`` (or two), or counts ``END`` as a divergence;
8. a kind this daemon has not built is acted on instead of parked;
10. one invocation from ``START`` does not visit the nodes in recipe order or
    does not stop at ``await_outcome`` with the wait's payload; a resumed
    thread does not continue from Core's rows; a full stack review does not
    end the thread;
11. (X1) ``perform`` runs without the workflow lock, or with it held by the
    invoking task (a close inside an action re-enters the lock and must not
    deadlock), or a task created inside the node gets in beside it;
12. (X2) a ``perform`` that changes nothing runs again in the same invocation
    (M4's ``_advance`` returns), or the mark lands in graph state;
13. (X4) ``TaskClosed`` is not performed by ``close``, is performed twice or
    outside the lock, or the thread does not end.
"""

import asyncio
import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from switchboard.core.service import Core
from switchboard.workflow import kinds, records, transitions
from switchboard.workflow.engine import (
    DeliveryEngine,
    Finish,
    RaiseGate,
    ReadOutput,
    StartAgentStep,
    TaskClosed,
    Wait,
)
from switchboard.workflow.graph import build, deps
from switchboard.workflow.graph import state as st
from switchboard.workflow.graph.saves import strict_serde
from switchboard.workflow.graph.spec import DELIVER_V1, END, GRAPHS, STACK_V1, START
from tests import workflow_fixtures
from tests.workflow_fixtures import make_task

deps.require_langgraph()

from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.types import Command  # noqa: E402

core_db = workflow_fixtures.core_db
KICK = Command(resume={"cause": "kick"})


class Crash(BaseException):
    """A simulated process death inside a node."""


# --- the scripted engine ---


@dataclass
class Entry:
    """One scripted decision. `action`: an action, or `f(view) -> action` (it may
    raise, e.g. KindNotBuilt). `effect(engine, view)` (sync or async) is what
    `perform` does to Core's rows; `advance` moves the script on afterwards."""

    action: Any
    effect: Callable[..., Any] | None = None
    advance: bool = True


def _open(cls: type) -> Callable[[records.WorkflowView], Any]:
    return lambda view: cls(view.open_step.id)


class ScriptedEngine:
    def __init__(self, core: Core, wf_id: str, script: list[Entry]) -> None:
        self.core, self.wf_id, self.script = core, wf_id, script
        self.pos = 0
        self.failed = False
        self.fail_changes = True  # fail_unexpected raises a question (M4)
        self.performed: list[tuple[Any, Any, Any]] = []  # action, task, owner
        self.failures: list[tuple[Any, Exception]] = []
        self.decides = 0
        self._waiting: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._owners: dict[str, Any] = {}
        self._lock_users: dict[str, int] = {}

    def _scripted(self, view: records.WorkflowView) -> Any:
        a = self.script[self.pos].action
        return a(view) if callable(a) else a

    def decide_for(self, view: records.WorkflowView) -> Any:
        self.decides += 1
        if view.workflow.status in records.TERMINAL:
            return Wait(view.workflow.status)
        if self.failed:
            return Wait("waiting for the operator")
        return self._scripted(view)

    async def perform(self, view: records.WorkflowView, action: Any) -> None:
        me = asyncio.current_task()
        self.performed.append((action, me, self._owners.get(view.workflow.id)))
        entry = self.script[self.pos]
        assert self._scripted(view) == action
        if entry.effect is not None:
            out = entry.effect(self, view)
            if inspect.isawaitable(out):
                await out
        if entry.advance:
            self.pos += 1

    async def fail_unexpected(self, wf_id: str, action: Any, exc: Exception) -> None:
        self.failures.append((action, exc))
        self.failed = self.fail_changes

    def fingerprint(self, view: records.WorkflowView) -> tuple:
        return (
            self.pos,
            self.failed,
            view.workflow.status,
            tuple((s.id, s.state) for s in view.steps),
            view.question.id if view.question else None,
        )

    def workflow_lock(self, wf_id: str):
        return DeliveryEngine._wf_lock(self, wf_id)  # the engine's own lock code


class Progs:
    """The executor's per-invocation Progress (X2): fresh for every invocation."""

    def __init__(self) -> None:
        self.by: dict[str, st.Progress] = {}

    def __call__(self, wf_id: str) -> st.Progress:
        return self.by.setdefault(wf_id, st.Progress())

    def new_invocation(self) -> None:
        self.by.clear()


# --- rows and runs ---


def _setup(core: Core, kind: str = "deliver", **admit) -> tuple[str, str]:
    graph = "deliver/1" if kind == "deliver" else "review_stack/1"
    task_id = make_task(core, workflow=kind)
    with core.tx():
        wf = transitions.create_workflow_tx(
            core,
            task_id=task_id,
            personas={},
            cycle_cap=5,
            branch="sb/t",
            base_ref="main",
            repo_slug="octo/app",
            kind=kind,
        )
        first = transitions.admit_tx(
            core,
            wf,
            by="operator",
            via="api",
            start_sha="a" * 40,
            message_id=None,
            executor="langgraph",
            executor_version=graph,
            executor_reason="setting",
            **admit,
        )
        transitions.ensure_graph_thread_tx(core, wf, graph=graph)
    return wf, first


def _running(e: ScriptedEngine, view: records.WorkflowView) -> None:
    transitions.cas_step(e.core, view.open_step.id, ("pending",), "running")


def _waiting(e: ScriptedEngine, view: records.WorkflowView) -> None:
    transitions.cas_step(e.core, view.open_step.id, ("pending",), "waiting")


def _next(kind: str | None, **input_: Any) -> Callable[..., Any]:
    def effect(e: ScriptedEngine, view: records.WorkflowView) -> None:
        transitions.close_and_next(
            e.core, view.open_step.id, "succeeded", kind, input=input_ or None
        )

    return effect


# M5 wave review fix: the nodes and the router read the workflow from the
# config (S1), as the executor sets it; direct calls pass it too.
def _cfg(wf: str) -> dict:
    return {"configurable": {"thread_id": wf, "workflow_id": wf}}


# end M5 wave review fix


def _app(spec: Any, engine: ScriptedEngine, progs: Progs) -> Any:
    return build.compile_graph(spec, engine, InMemorySaver(serde=strict_serde()), progs)


async def _run(app: Any, inp: Any, wf: str) -> tuple[list[str], list[dict]]:
    """One invocation: the nodes that finished, in order, and the pauses."""
    seen: list[str] = []
    paused: list[dict] = []
    async for chunk in app.astream(
        inp, _cfg(wf), stream_mode="updates", durability="sync"
    ):
        for name, update in chunk.items():
            if name == "__interrupt__":
                paused.extend(i.value for i in update)
            else:
                seen.append(name)
    return seen, paused


def _start(core: Core, wf: str, spec: Any = DELIVER_V1) -> dict:
    return dict(st.initial_state(records.load_view(core, wf), spec))


def _diverged(core: Core, wf: str) -> list[dict]:
    return [e for e in core.events_for("workflow", wf) if e["kind"] == "graph.diverged"]


def _assert_ids_only(payload: dict) -> None:
    assert st.check_primitive(payload) is payload
    assert set(payload) == {"key", "reason", "step_id", "run_id", "question_id"}


# --- 3: async everywhere ---


def test_every_node_and_the_router_are_coroutine_functions(core_db):
    core, _ = core_db
    wf, _ = _setup(core)
    eng, progs = ScriptedEngine(core, wf, []), Progs()
    for spec in GRAPHS.values():
        for name in (*spec.phase_nodes, *build.ACTING):
            fn = build._acting_node(spec, eng, progs, name)
            assert inspect.iscoroutinefunction(fn), name
        assert inspect.iscoroutinefunction(build._await_node(spec, eng, progs))
        assert inspect.iscoroutinefunction(build._router(spec, eng, progs))
        app = build.compile_graph(spec, eng, None, progs)
        assert set(app.builder.nodes) == set(spec.nodes)
        for name, node in app.builder.nodes.items():
            assert inspect.iscoroutinefunction(node.runnable.afunc), name
            assert node.runnable.func is None, name
        assert set(app.builder.branches) == {START, *spec.nodes}
        for branches in app.builder.branches.values():
            for branch in branches.values():
                assert inspect.iscoroutinefunction(branch.path.afunc)


# --- 4: a node acts only for its own action ---


async def test_a_node_whose_action_belongs_elsewhere_does_nothing(core_db):
    core, _ = core_db
    wf, _plan = _setup(core)
    eng, progs = ScriptedEngine(core, wf, [Entry(_open(StartAgentStep))]), Progs()
    eng._waiting[wf] = "sentinel"
    node = build._acting_node(DELIVER_V1, eng, progs, "build")
    # M5 wave review fix: the config argument
    out = await node({"workflow_id": wf, "last_node": "plan"}, _cfg(wf))
    assert out == {"last_node": "build"}
    assert eng.performed == [] and eng.failures == []
    assert eng._waiting[wf] == "sentinel" and progs(wf).hold is None
    for name in ("failure", "finish", "close"):
        node = build._acting_node(DELIVER_V1, eng, progs, name)
        assert await node({"workflow_id": wf}, _cfg(wf)) == {"last_node": name}
    # end M5 wave review fix
    assert eng.performed == []


# --- 5: Conflict, Exception, BaseException ---


async def test_one_conflict_routes_again_and_the_retry_proceeds(core_db):
    core, _ = core_db
    wf, _plan = _setup(core)
    calls = []

    def conflict_once(e, view):
        calls.append(1)
        if len(calls) == 1:
            raise transitions.Conflict("lost a race")
        _running(e, view)

    script = [Entry(_open(StartAgentStep), effect=conflict_once), Entry(Wait("w"))]
    eng, progs = ScriptedEngine(core, wf, script), Progs()
    seen, paused = await _run(_app(DELIVER_V1, eng, progs), _start(core, wf), wf)
    assert seen == ["plan", "plan"]
    assert len(eng.performed) == 2 and eng.failures == []
    assert [p["reason"] for p in paused] == ["w"]


async def test_a_second_conflict_on_the_same_mark_is_asked_once(core_db):
    core, _ = core_db
    wf, plan = _setup(core)

    def conflict(e, view):
        raise transitions.Conflict("step is not open")

    script = [Entry(_open(StartAgentStep), effect=conflict)]
    eng, progs = ScriptedEngine(core, wf, script), Progs()
    seen, paused = await _run(_app(DELIVER_V1, eng, progs), _start(core, wf), wf)
    assert seen == ["plan", "plan"]
    assert len(eng.failures) == 1
    action, exc = eng.failures[0]
    assert action == StartAgentStep(plan) and isinstance(exc, transitions.Conflict)
    view = records.load_view(core, wf)
    assert paused == [st.wait_payload(view, Wait("waiting for the operator"))]


async def test_a_second_conflict_whose_question_changes_nothing_parks(core_db):
    core, _ = core_db
    wf, _plan = _setup(core)

    def conflict(e, view):
        raise transitions.Conflict("step is not open")

    script = [Entry(_open(StartAgentStep), effect=conflict)]
    eng, progs = ScriptedEngine(core, wf, script), Progs()
    eng.fail_changes = False  # e.g. a question was already pending
    seen, paused = await _run(_app(DELIVER_V1, eng, progs), _start(core, wf), wf)
    assert seen == ["plan", "plan"] and len(eng.failures) == 1
    view = records.load_view(core, wf)
    mark = st.mark_hash(eng.fingerprint(view))
    assert paused == [st.hold_payload(view, "in progress", mark)]


async def test_another_exception_is_asked_once_and_never_escapes(core_db):
    core, _ = core_db
    wf, plan = _setup(core)

    def boom(e, view):
        raise RuntimeError("a bug in a performer")

    script = [Entry(_open(StartAgentStep), effect=boom)]
    eng, progs = ScriptedEngine(core, wf, script), Progs()
    seen, paused = await _run(_app(DELIVER_V1, eng, progs), _start(core, wf), wf)
    assert seen == ["plan"]
    assert [(a, type(x)) for a, x in eng.failures] == [
        (StartAgentStep(plan), RuntimeError)
    ]
    assert [p["reason"] for p in paused] == ["waiting for the operator"]


async def test_a_base_exception_propagates_and_leaves_the_node_pending(core_db):
    core, _ = core_db
    wf, _plan = _setup(core)

    def die(e, view):
        raise Crash()

    script = [Entry(_open(StartAgentStep), effect=die)]
    eng, progs = ScriptedEngine(core, wf, script), Progs()
    app = _app(DELIVER_V1, eng, progs)
    with pytest.raises(Crash):
        await _run(app, _start(core, wf), wf)
    snap = await app.aget_state(_cfg(wf))
    assert snap.next == ("plan",)
    assert eng.failures == []
    assert wf not in eng._owners and not eng._locks[wf].locked()


# --- 6: await_outcome ---


async def test_await_outcome_interrupts_only_for_a_wait_or_a_hold(core_db, monkeypatch):
    import langgraph.types

    core, _ = core_db
    wf, _plan = _setup(core)
    calls: list[dict] = []
    monkeypatch.setattr(
        langgraph.types, "interrupt", lambda v: calls.append(v) or {"cause": "kick"}
    )
    script = [Entry(Wait("capacity")), Entry(_open(StartAgentStep))]
    eng, progs = ScriptedEngine(core, wf, script), Progs()
    # M5 wave review fix: the config argument (every call below)
    await_outcome = build._await_node(DELIVER_V1, eng, progs)

    def node(state):
        return await_outcome(state, _cfg(wf))

    # end M5 wave review fix
    events = len(core.events_for("workflow", wf))
    state = {"workflow_id": wf, "last_node": "plan"}

    assert await node(state) == {"last_node": "await_outcome"}
    view = records.load_view(core, wf)
    assert calls == [st.wait_payload(view, Wait("capacity"))]
    _assert_ids_only(calls[0])

    eng.pos = 1  # Core moved on: an action, no hold -> nothing to wait for
    calls.clear()
    assert await node(state) == {"last_node": "await_outcome"}
    assert calls == []

    progs(wf).hold = ("in progress", "abc123")  # X2: parked on the mark
    assert await node(state) == {"last_node": "await_outcome"}
    assert calls == [st.hold_payload(view, "in progress", "abc123")]
    _assert_ids_only(calls[0])
    assert calls[0]["key"] == ["hold", "abc123"]

    transitions.set_status(core, wf, "cancelled")  # X3: terminal, no pause
    calls.clear()
    progs.new_invocation()
    assert await node(state) == {"last_node": "await_outcome"}
    assert calls == []
    # no side effect: nothing performed, asked or recorded by the node itself
    assert eng.performed == [] and eng.failures == [] and eng._waiting == {}
    assert len(core.events_for("workflow", wf)) == events + 1  # the cancel


async def test_a_terminal_workflow_routes_from_start_to_end(core_db):
    core, _ = core_db
    wf, _plan = _setup(core)
    transitions.set_status(core, wf, "manual")
    eng, progs = ScriptedEngine(core, wf, []), Progs()
    app = _app(DELIVER_V1, eng, progs)
    seen, paused = await _run(app, _start(core, wf), wf)
    assert seen == [] and paused == []
    snap = await app.aget_state(_cfg(wf))
    assert snap.next == () and st.position_from(snap)["node"] == END
    assert _diverged(core, wf) == []


# --- 7: the divergence alarm ---


async def test_the_router_follows_core_and_raises_the_alarm_once(core_db):
    core, _ = core_db
    wf, plan = _setup(core)
    build_id = transitions.close_and_next(core, plan, "succeeded", "build")
    eng, progs = ScriptedEngine(core, wf, [Entry(_open(StartAgentStep))]), Progs()
    # M5 wave review fix: the config argument (every call below)
    router = build._router(DELIVER_V1, eng, progs)

    def route(state):
        return router(state, _cfg(wf))

    # end M5 wave review fix

    assert await route({"workflow_id": wf, "last_node": "plan"}) == "build"
    got = _diverged(core, wf)
    assert len(got) == 1
    assert {k: got[0][k] for k in ("src", "dst", "step_id", "action")} == {
        "src": "plan",
        "dst": "build",
        "step_id": build_id,
        "action": "StartAgentStep",
    }
    assert records.graph_thread(core, wf).diverged == 1
    for last in ("await_outcome", "build", "freeze", "validate", "review", START):
        assert await route({"workflow_id": wf, "last_node": last}) == "build"
    assert len(_diverged(core, wf)) == 1

    transitions.set_status(core, wf, "cancelled")
    assert await route({"workflow_id": wf, "last_node": "plan"}) == END
    assert await route({"workflow_id": wf, "last_node": "publish"}) == END
    assert len(_diverged(core, wf)) == 1
    assert records.graph_thread(core, wf).diverged == 1
    assert eng.performed == []


# --- 8: a kind not built ---


async def test_a_kind_not_built_parks_on_hold_and_acts_on_nothing(core_db):
    core, _ = core_db
    wf, _plan = _setup(core)

    def not_built(view):
        raise kinds.KindNotBuilt("workflow kind 'x' is not built in this daemon")

    eng, progs = ScriptedEngine(core, wf, [Entry(not_built)]), Progs()
    seen, paused = await _run(_app(DELIVER_V1, eng, progs), _start(core, wf), wf)
    assert seen == [] and eng.performed == [] and eng.failures == []
    view = records.load_view(core, wf)
    assert paused == [
        st.hold_payload(
            view, "workflow kind 'x' is not built in this daemon", "not-decidable"
        )
    ]
    node = build._acting_node(DELIVER_V1, eng, progs, "plan")
    progs.new_invocation()
    # M5 wave review fix: the config argument
    assert await node({"workflow_id": wf}, _cfg(wf)) == {"last_node": "plan"}
    # end M5 wave review fix
    assert progs(wf).hold == (
        "workflow kind 'x' is not built in this daemon",
        "not-decidable",
    )


# --- 10: the recipe, in order ---


async def test_the_delivery_walks_the_recipe_and_parks_at_each_wait(core_db):
    core, _ = core_db
    wf, plan = _setup(core)
    script = [
        Entry(_open(StartAgentStep), effect=_running),
        Entry(Wait("agent working")),
        Entry(_open(ReadOutput), effect=_next("plan_gate")),
        Entry(_open(RaiseGate), effect=_waiting),
        Entry(Wait("waiting for the operator")),
        Entry(_open(StartAgentStep), effect=_running),
        Entry(Wait("agent working")),
    ]
    eng, progs = ScriptedEngine(core, wf, script), Progs()
    app = _app(DELIVER_V1, eng, progs)

    seen, paused = await _run(app, _start(core, wf), wf)
    assert seen == ["plan"]
    view = records.load_view(core, wf)
    assert paused == [st.wait_payload(view, Wait("agent working"))]
    assert paused[0]["key"] == [
        "agent working",
        "active",
        plan,
        "running",
        None,
        None,
        None,
    ]
    snap = await app.aget_state(_cfg(wf))
    assert snap.next == ("await_outcome",)
    assert st.position_from(snap)["interrupt"] == paused[0]

    eng.pos += 1  # the run went idle (Core's rows, outside the graph)
    progs.new_invocation()
    seen, paused = await _run(app, KICK, wf)
    assert seen == ["await_outcome", "plan", "plan_gate"]
    view = records.load_view(core, wf)
    gate = view.open_step.id
    assert paused == [st.wait_payload(view, Wait("waiting for the operator"))]

    # Core applies the approval before the kick: the build step opens
    build_id = transitions.close_and_next(core, gate, "succeeded", "build")
    eng.pos += 1
    progs.new_invocation()
    seen, paused = await _run(app, KICK, wf)
    assert seen == ["await_outcome", "build"]
    view = records.load_view(core, wf)
    assert paused == [st.wait_payload(view, Wait("agent working"))]
    assert paused[0]["step_id"] == build_id

    assert [type(a).__name__ for a, _t, _o in eng.performed] == [
        "StartAgentStep",
        "ReadOutput",
        "RaiseGate",
        "StartAgentStep",
    ]
    assert eng.failures == [] and _diverged(core, wf) == []
    snap = await app.aget_state(_cfg(wf))
    assert set(snap.values) <= set(st.GraphState.__annotations__)
    assert snap.values["step_id"] == build_id
    assert snap.values["step_kind"] == "build"
    assert snap.values["last_node"] == "build"
    assert snap.values["graph"] == "deliver/1"


async def test_a_whole_stack_review_runs_in_one_invocation_and_ends(core_db):
    core, _ = core_db
    wf, _gate = _setup(
        core,
        "review_stack",
        first_step="stack_gate",
        first_input={"snapshot_id": "ss_1", "count": 2},
    )

    def complete(e, view):
        transitions.set_status(e.core, wf, "completed")

    pr = {"snapshot_id": "ss_1", "count": 2}
    script = [
        Entry(_open(RaiseGate), effect=_next("review_pr", position=1, **pr)),
        Entry(_open(StartAgentStep), effect=_running),
        Entry(_open(ReadOutput), effect=_next("review_pr", position=2, **pr)),
        Entry(_open(StartAgentStep), effect=_running),
        Entry(_open(ReadOutput), effect=_next("review_combined", **pr)),
        Entry(_open(StartAgentStep), effect=_running),
        Entry(_open(ReadOutput), effect=_next(None)),
        Entry(Finish("completed"), effect=complete),
    ]
    eng, progs = ScriptedEngine(core, wf, script), Progs()
    app = _app(STACK_V1, eng, progs)
    seen, paused = await _run(app, _start(core, wf, STACK_V1), wf)
    assert seen == [
        "stack_gate",
        "review_pr",
        "review_pr",
        "review_pr",
        "review_pr",
        "review_combined",
        "review_combined",
        "finish",
    ]
    assert paused == [] and eng.failures == [] and _diverged(core, wf) == []
    snap = await app.aget_state(_cfg(wf))
    assert snap.next == () and snap.values["last_node"] == "finish"
    assert st.position_from(snap)["node"] == END


# --- 11: X1 ---


async def test_x1_the_node_task_owns_the_workflow_lock_while_it_performs(core_db):
    core, _ = core_db
    wf, _plan = _setup(core)
    seen: dict[str, Any] = {}
    order: list[str] = []

    async def effect(e, view):
        me = asyncio.current_task()
        seen["owner"], seen["me"] = e._owners.get(wf), me

        async def contender():
            async with e.workflow_lock(wf):
                order.append("contender")

        seen["contender"] = asyncio.get_running_loop().create_task(contender())
        async with e.workflow_lock(wf):  # re-entered, as _close_workflow does
            await asyncio.sleep(0.01)
            order.append("re-entered")
        _running(e, view)
        order.append("performed")

    script = [Entry(_open(StartAgentStep), effect=effect), Entry(Wait("w"))]
    eng, progs = ScriptedEngine(core, wf, script), Progs()
    invoker = asyncio.current_task()
    app = _app(DELIVER_V1, eng, progs)
    seen_nodes, _ = await asyncio.wait_for(_run(app, _start(core, wf), wf), 5)
    await asyncio.wait_for(seen["contender"], 5)
    assert seen_nodes == ["plan"]
    assert seen["owner"] is seen["me"] and seen["me"] is not invoker
    assert order == ["re-entered", "performed", "contender"]
    assert wf not in eng._owners and not eng._locks[wf].locked()


# --- 12: X2 ---


@pytest.mark.parametrize("busy", [None, "workspace busy (ws_1)"])
async def test_x2_no_progress_parks_on_hold_after_one_execution(core_db, busy):
    core, _ = core_db
    wf, _plan = _setup(core)

    def nothing(e, view):
        if busy:
            e._waiting[wf] = busy

    script = [Entry(_open(StartAgentStep), effect=nothing, advance=False)]
    eng, progs = ScriptedEngine(core, wf, script), Progs()
    app = _app(DELIVER_V1, eng, progs)
    seen, paused = await _run(app, _start(core, wf), wf)
    assert seen == ["plan"] and len(eng.performed) == 1
    view = records.load_view(core, wf)
    mark = st.mark_hash(eng.fingerprint(view))
    reason = busy or "in progress"
    assert paused == [st.hold_payload(view, reason, mark)]
    assert paused[0]["key"] == ["hold", mark]
    assert eng._waiting[wf] == reason
    assert st.current_key(eng, view, StartAgentStep(_plan)) == ["hold", mark]
    snap = await app.aget_state(_cfg(wf))
    assert set(snap.values) <= set(st.GraphState.__annotations__)
    assert mark not in repr(snap.values)  # the mark lives in Progress only

    # the next invocation has a fresh Progress: one more execution, parked again
    progs.new_invocation()
    seen, paused = await _run(app, KICK, wf)
    assert seen == ["await_outcome", "plan"] and len(eng.performed) == 2
    assert [p["key"] for p in paused] == [["hold", mark]]


# --- 13: X4 ---


async def test_x4_task_closed_runs_once_in_close_under_the_lock_then_ends(core_db):
    core, _ = core_db
    wf, _plan = _setup(core)

    async def close(e, view):
        async with e.workflow_lock(wf):  # _close_workflow re-enters the lock
            transitions.set_status(e.core, wf, "cancelled")

    eng = ScriptedEngine(core, wf, [Entry(TaskClosed("cancelled"), effect=close)])
    progs = Progs()
    app = _app(DELIVER_V1, eng, progs)
    seen, paused = await asyncio.wait_for(_run(app, _start(core, wf), wf), 5)
    assert seen == ["close"] and paused == []
    assert len(eng.performed) == 1
    action, task, owner = eng.performed[0]
    assert action == TaskClosed("cancelled") and owner is task
    snap = await app.aget_state(_cfg(wf))
    assert snap.next == () and snap.values["last_node"] == "close"
    assert snap.values["last_action"] == "TaskClosed:cancelled"
    assert _diverged(core, wf) == []
