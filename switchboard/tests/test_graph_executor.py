"""M5 Task 8: ``LangGraphExecutor`` (spec §5.2, revision X1-X3) and its app
wiring (``DeliveryEngine.start_executors``, ``build(saver_factory=…)``, the
lifespan), over M4's shared ``world`` (real Core + RunManager + engine,
FakeRuntime workers, a real git repo behind a bare "GitHub" remote, the fake
gh) with ``delivery.executor: langgraph``, a real graph saves file in the
state dir and ``await engine.start_executors()`` (the lifespan's call).

031 Task 14: Deliver (deliver/1) went with B, so the executor is driven
through a real stack review (review_stack/1, the world's fixture stack):
its gate stands for Deliver's plan gate, its per-PR reviews for the plan
and build runs, and a stack's finish for the publish that closes the task.

Failure modes, written down before the code (plan Task 8, the as-built notes):
1. a LangGraph workflow does not reach its gate with one ``graph_threads``
   row, or its thread is not parked at ``await_outcome`` with the gate's
   question id in the payload;
2. a kick with nothing changed resumes the thread: a save or a Core row per
   kick (E8);
3. an answer resumes the thread more than once, or starts two runs;
4. a node left pending by a crash is not replayed (``None`` input), or its
   effect happens twice;
5. an unreadable save (junk blob, or a ``json`` type tag) stops the workflow
   or deletes rows, instead of a new generation that starts from Core (E6);
6. a graph-store error fails the step or asks, instead of waiting with
   "graph saves unavailable: …" (E29); a closed or failing store is taken
   for an unreadable save (a new generation per kick);
7. a Python workflow in the same daemon gets a ``graph_threads`` row, or
   moves differently than on a Python-only daemon;
8. a failed acceptance fails the LangGraph workflow's step, runs it on
   Python, or refuses a new admission; the repair to Python is not picked up;
9. a capacity wait writes a save, a step move or an ``advance`` per queue
   tick (M4's ``_still_waiting``, E33);
10. ``GraphRecursionError`` escapes (a failure question) or the next kick
    does not continue from the save;
11. ``engine.stop()`` leaves the store open, a rebuilt app cannot reopen it;
    a daemon set to python with no pinned workflow imports LangGraph, runs
    the acceptance or creates a saves file (E25);
12. (X1) a finish that closes the task inside its node deadlocks; a kick
    spawned inside a node runs a second invocation beside the first;
13. (X2) a start meeting ``WorkspaceBusy`` spins, or its parked hold (a save)
    keeps later kicks from retrying: reservations are not in the
    fingerprint, so the busy timer's re-kick must retry (one node execution,
    at most two saves) and start the step once the holder released;
    (M5 wave review fix: the re-kick reads the reservation first and resumes
    only once it is free: no node and no save while the holder holds);
14. (T1 FM3b) a resume sent to a thread with no save runs the graph from
    START: the executor resumes only a pending interrupt;
15. (T7) ``await_outcome`` has no side effect, so the executor must set the
    waiting reason from each pause, as M4's ``_advance`` does;
16. (T7) ``NotFound`` raised by ``await_outcome`` or the router becomes a
    failure question or a crash instead of M4's logged "does not exist";
17. (T5) the ``executor.acceptance`` event stays in the WAL, so the doctor's
    immutable read shows the previous start's result.
"""

import asyncio
import json
import logging
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.core import capacity
from switchboard.core.runs import StartWaiting
from switchboard.core.service import NotFound
from switchboard.runtimes.fake import FakeRuntime
from switchboard.workflow import executors, records, transitions
from switchboard.workflow.graph import acceptance, deps, saves
from switchboard.workflow.graph import executor as gx
from tests import workflow_fixtures

deps.require_langgraph()

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver  # noqa: E402
from langgraph.types import Command  # noqa: E402

world = workflow_fixtures.world
TABLES = (
    "tasks", "workflows", "workflow_steps", "workflow_questions", "events",
    "runs", "graph_threads", "reservations", "workspaces",
)  # fmt: skip


class Crash(BaseException):
    """A simulated process death inside a node (m4_harness.Crash's kind)."""


def use_setting(w, executor: str) -> None:
    cfg = w.config
    delivery = cfg.settings.delivery.model_copy(update={"executor": executor})
    cfg.settings = cfg.settings.model_copy(update={"delivery": delivery})


@pytest.fixture
async def lg(world):
    """The world on a daemon set to langgraph, its acceptance passed."""
    use_setting(world, "langgraph")
    await world.engine.start_executors(env={})
    status = world.engine.executor_status["langgraph"]
    assert status.passed, status.reason
    return world


# 031 Task 14: a stack review stands in for Deliver's delivery.
GRAPH = "review_stack/1"


def stack_of(w, *, gate: bool = False) -> workflow_fixtures.StackWorld:
    """The world's fixture stack, made once per world (`gate`: PR 13 carries
    agent configuration, so each review opens at `stack_gate`)."""
    sw = getattr(w, "_t14_stack", None)
    if sw is None:
        sw = workflow_fixtures.StackWorld(w, agent_config=gate)
        w._t14_stack = sw
    return sw


def lg_stack(
    w, *, gate: bool = False, prs: tuple[int, ...] = (11, 12, 13)
) -> workflow_fixtures.StackAdmitted:
    """A stack review admitted on langgraph (review_stack/1)."""
    real = transitions.admit_tx

    def admit_tx(*a, **k):
        return real(*a, **k, executor="langgraph", executor_version=GRAPH,
                    executor_reason="setting")  # fmt: skip

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(transitions, "admit_tx", admit_tx)
        return stack_of(w, gate=gate).admit(prs=prs)


def py_stack(
    w, *, gate: bool = False, prs: tuple[int, ...] = (11, 12, 13)
) -> workflow_fixtures.StackAdmitted:
    """A stack review admitted on python (the raw admit)."""
    return stack_of(w, gate=gate).admit(prs=prs)


def ex_of(w) -> gx.LangGraphExecutor:
    ex = w.engine._executors["langgraph"]
    assert isinstance(ex, gx.LangGraphExecutor)
    return ex


class GraphSpy:
    """The compiled graph, recording each `ainvoke` input."""

    def __init__(self, graph):
        self.graph, self.inputs = graph, []

    async def ainvoke(self, inp, cfg, **kw):
        self.inputs.append(inp)
        return await self.graph.ainvoke(inp, cfg, **kw)

    def __getattr__(self, name):
        return getattr(self.graph, name)


def spy_graph(w) -> GraphSpy:
    ex = ex_of(w)
    ex._graph(GRAPH)
    spy = GraphSpy(ex._compiled[GRAPH])
    ex._compiled[GRAPH] = spy
    return spy


def counts(core) -> dict[str, int]:
    return {
        t: core.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES
    }


async def n_saves(w, wf_id: str) -> int:
    return len(await ex_of(w).history(wf_id, limit=100_000))


def thread(w, wf_id: str) -> records.GraphThread | None:
    return records.graph_thread(w.core, wf_id)


def failed_steps(w, wf_id: str) -> list:
    return [s for s in w.steps(wf_id) if s.state == "failed"]


async def to_gate(w, d) -> records.Question:
    """A gated stack review asks at its gate (Deliver's plan gate's stand-in)."""
    await w.advance(d.wf_id)
    q = w.question(d.wf_id)
    assert q is not None and q.body["gate"] == "stack_config"
    return q


async def allowed(w, d):
    q = await to_gate(w, d)
    await w.answer(q.id, {"action": "allow"})
    review = w.open_step(d.wf_id)
    assert review.kind == "review_pr" and review.state == "running"
    return review


async def reviewed(w, step_id: str) -> None:
    """The step's reviewer approves and ends its turn."""
    await stack_of(w).review(step_id)


def runs_of_step(w, step_id: str) -> list:
    return [
        r for r in w.core.conn.execute(
            "SELECT id FROM runs WHERE step_id = ?", (step_id,)
        ).fetchall()
    ]  # fmt: skip


# --- 1, 2, 3, 15 --------------------------------------------------------------


async def test_a_workflow_parks_at_its_gate_and_resumes_once(lg):
    w = lg
    d = lg_stack(w, gate=True)
    q = await to_gate(w, d)
    assert runs_of_step(w, d.first_step_id) == []  # a gate runs no agent
    assert w.core.conn.execute("SELECT COUNT(*) FROM graph_threads").fetchone()[0] == 1
    t = thread(w, d.wf_id)
    assert t.thread_id == d.wf_id and t.generation == 1 and t.graph == GRAPH
    assert t.position["node"] == "await_outcome"
    assert t.position["interrupt"]["question_id"] == q.id
    # 15: the pause's reason is the waiting reason, as on the python path
    wait = w.engine.decide_for(w.view(d.wf_id))
    assert w.engine._waiting[d.wf_id] == wait.reason
    assert w.engine.waiting_reason(d.wf_id) == wait.reason
    history = await ex_of(w).history(d.wf_id)
    assert history[0]["interrupt"]["question_id"] == q.id
    assert (
        ex_of(w).describe(w.engine, records.get_workflow(w.core, d.wf_id))["version"]
        == GRAPH
    )

    # 2: ten kicks with nothing changed: no save, no Core row
    spy = spy_graph(w)
    before_saves, before_rows = await n_saves(w, d.wf_id), counts(w.core)
    for _ in range(10):
        await w.advance(d.wf_id)
    assert spy.inputs == []
    assert await n_saves(w, d.wf_id) == before_saves
    assert counts(w.core) == before_rows
    assert thread(w, d.wf_id) == t
    assert w.engine.waiting_reason(d.wf_id) == wait.reason

    # 3: the answer resumes once and starts one review run
    await w.answer(q.id, {"action": "allow"})
    resumes = [i for i in spy.inputs if isinstance(i, Command)]
    assert len(resumes) == 1 and resumes[0].resume == {"cause": "kick"}
    assert len(spy.inputs) == 1
    review = w.open_step(d.wf_id)
    assert review.kind == "review_pr" and review.state == "running"
    assert len(runs_of_step(w, review.id)) == 1
    assert thread(w, d.wf_id).position["node"] == "await_outcome"
    assert failed_steps(w, d.wf_id) == []


# --- 4, 14 --------------------------------------------------------------------


async def test_a_node_pending_at_a_crash_is_replayed_once(lg, monkeypatch):
    w = lg
    d = lg_stack(w)
    spy = spy_graph(w)
    real = w.engine.perform
    crashed: list[str] = []

    async def perform_then_die(view, action):
        await real(view, action)  # the effect is in Core ...
        if not crashed:
            crashed.append(type(action).__name__)
            raise Crash  # ... and the node never finished

    monkeypatch.setattr(w.engine, "perform", perform_then_die)
    with pytest.raises(Crash):
        await w.engine.advance(d.wf_id)
    assert crashed == ["StartAgentStep"]
    snap_next = thread(w, d.wf_id).position  # nothing recorded yet
    assert snap_next == {}
    started = len(w.claude.started)
    assert started == 1
    await w.advance(d.wf_id)
    assert spy.inputs[0] is not None  # START: the initial state
    assert spy.inputs[1] is None  # the replay
    assert len(w.claude.started) == started  # the effect happened once
    assert len(runs_of_step(w, d.first_step_id)) == 1
    assert thread(w, d.wf_id).position["node"] == "await_outcome"
    assert failed_steps(w, d.wf_id) == []


async def test_no_resume_is_sent_to_a_thread_without_a_save(lg):
    w = lg
    d = lg_stack(w)
    spy = spy_graph(w)
    await w.advance(d.wf_id)
    assert len(spy.inputs) == 1 and not isinstance(spy.inputs[0], Command)
    assert spy.inputs[0]["workflow_id"] == d.wf_id
    assert len(runs_of_step(w, d.first_step_id)) == 1


# --- 5 ------------------------------------------------------------------------


def _newest_save(path: Path, thread_id: str) -> str:
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT checkpoint_id FROM checkpoints WHERE thread_id = ?"
            " ORDER BY checkpoint_id DESC LIMIT 1",
            (thread_id,),
        ).fetchone()[0]


def _rows(path: Path, thread_id: str) -> int:
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", (thread_id,)
        ).fetchone()[0]


@pytest.mark.parametrize("damage", ["junk", "json"])
async def test_an_unreadable_save_starts_a_new_generation(lg, damage):
    w = lg
    d = lg_stack(w)
    await w.advance(d.wf_id)  # PR 11's review run is started; the thread parks
    path = saves.saves_path(w.config.settings)
    newest = _newest_save(path, d.wf_id)
    old_rows = _rows(path, d.wf_id)
    sql = (
        "UPDATE checkpoints SET checkpoint = x'c1c1c1c1' WHERE checkpoint_id = ?"
        if damage == "junk"
        else "UPDATE checkpoints SET type = 'json' WHERE checkpoint_id = ?"
    )
    with sqlite3.connect(path) as conn:
        conn.execute(sql, (newest,))
    await reviewed(w, d.first_step_id)  # run_idle kicks the workflow
    t = thread(w, d.wf_id)
    assert (t.generation, t.thread_id) == (2, f"{d.wf_id}:g2")
    resets = [
        e for e in w.core.events_for("workflow", d.wf_id)
        if e["kind"] == "graph.thread_reset"
    ]  # fmt: skip
    assert len(resets) == 1 and resets[0]["old_thread_id"] == d.wf_id
    assert _rows(path, d.wf_id) == old_rows  # nothing deleted
    nxt = w.open_step(d.wf_id)  # the workflow went on: PR 12's review
    assert nxt.kind == "review_pr" and nxt.input["position"] == 2
    assert nxt.state == "running" and len(runs_of_step(w, nxt.id)) == 1
    assert t.position["node"] == "await_outcome"
    assert failed_steps(w, d.wf_id) == []


# --- 6 ------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["aget_tuple", "aput"])
async def test_a_graph_store_error_waits_with_the_reason(lg, monkeypatch, where):
    w = lg
    d = lg_stack(w)

    async def broken(self, *a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(AsyncSqliteSaver, where, broken)
    await w.advance(d.wf_id)
    reason = w.engine.waiting_reason(d.wf_id)
    assert reason.startswith("graph saves unavailable: "), reason
    assert "disk I/O error" in reason
    assert w.engine._executor_waits[d.wf_id] == "langgraph"
    assert w.question(d.wf_id) is None
    assert failed_steps(w, d.wf_id) == []
    assert thread(w, d.wf_id).generation == 1
    monkeypatch.undo()
    await w.advance(d.wf_id)  # the store is back: the workflow moves on
    assert w.step(d.first_step_id).state == "running"
    assert d.wf_id not in w.engine._executor_waits


async def test_a_closed_store_is_not_an_unreadable_save(lg):
    w = lg
    d = lg_stack(w)
    await w.advance(d.wf_id)
    await ex_of(w).store.conn.close()
    for _ in range(3):
        await w.advance(d.wf_id)
    assert w.engine.waiting_reason(d.wf_id).startswith("graph saves unavailable")
    assert thread(w, d.wf_id).generation == 1
    assert w.question(d.wf_id) is None and failed_steps(w, d.wf_id) == []


# --- 7 ------------------------------------------------------------------------


def _shape(w, wf_id: str) -> dict:
    return {
        "steps": [(s.kind, s.state) for s in w.steps(wf_id)],
        "events": [e["kind"] for e in w.core.events_for("workflow", wf_id)],
        "question": (q := w.question(wf_id)) and q.kind,
        "waiting": w.engine.waiting_reason(wf_id),
    }


async def test_a_python_workflow_beside_langgraph_stays_python(world):
    w = world
    # each reviews PR 13, whose agent configuration opens a gate
    alone = py_stack(w, gate=True, prs=(13,))  # before LangGraph started
    await to_gate(w, alone)
    use_setting(w, "langgraph")
    await w.engine.start_executors(env={})
    assert w.engine.executor_status["langgraph"].passed
    lgd = lg_stack(w, prs=(13,))
    py = py_stack(w, prs=(13,))  # admitted python (raw admit)
    await to_gate(w, lgd)
    await to_gate(w, py)
    assert thread(w, py.wf_id) is None and thread(w, alone.wf_id) is None
    assert thread(w, lgd.wf_id) is not None
    assert _shape(w, py.wf_id) == _shape(w, alone.wf_id)
    # the graph's gate reads the same as the python one (15)
    lg_shape = _shape(w, lgd.wf_id)
    assert lg_shape["steps"] == _shape(w, py.wf_id)["steps"]
    assert w.question(lgd.wf_id).body["gate"] == "stack_config"
    assert lg_shape["waiting"] == _shape(w, py.wf_id)["waiting"]


# --- 8 ------------------------------------------------------------------------


async def test_a_failed_acceptance_parks_langgraph_and_admits_python(world):
    w = world
    d = lg_stack(w, gate=True)  # pinned before the daemon started
    use_setting(w, "langgraph")
    await w.engine.start_executors(env={"LANGSMITH_TRACING": "true"})
    status = w.engine.executor_status["langgraph"]
    assert not status.passed and status.reason.startswith("tracing: ")
    assert "langgraph" not in w.engine._executors
    path = saves.saves_path(w.config.settings)
    await w.advance(d.wf_id)
    reason = w.engine.waiting_reason(d.wf_id)
    # M5 final fix B: the reason said once (P2-3)
    assert reason == (
        f"the LangGraph executor is unavailable: {status.reason}; "
        "see `switchboard doctor` (executor)"
    )
    # end M5 final fix B
    assert w.step(d.first_step_id).state == "pending"
    assert failed_steps(w, d.wf_id) == [] and w.question(d.wf_id) is None
    assert thread(w, d.wf_id) is None
    choice = executors.choose_for_admission(w.engine, "review_stack")
    assert (choice.executor, choice.version) == ("python", None)
    assert choice.reason == f"langgraph unavailable: {status.reason}"
    # the operator's repair, picked up by the tick's re-kick
    transitions.set_executor(w.core, d.wf_id, to="python", by="operator")
    assert w.engine.rekick_executor_waits() == [d.wf_id]
    await w.settle()
    q = w.question(d.wf_id)
    assert q is not None and q.body["gate"] == "stack_config"
    await w.answer(q.id, {"action": "allow"})
    assert w.open_step(d.wf_id).kind == "review_pr"
    assert thread(w, d.wf_id) is None
    assert not path.exists() or _rows(path, d.wf_id) == 0


# --- 9 ------------------------------------------------------------------------


async def test_a_capacity_wait_writes_nothing_per_tick(lg, monkeypatch):
    w = lg
    d = lg_stack(w, gate=True)
    q = await to_gate(w, d)
    until = w.core.clock().replace(year=2030)
    for alias in ("claude-a", "claude-b"):  # the Stack Reviewer's accounts
        capacity.set_cooldown(w.core, alias, until)
    await w.answer(q.id, {"action": "allow"})
    review = w.open_step(d.wf_id)
    assert (review.kind, review.state) == ("review_pr", "waiting_capacity")
    assert thread(w, d.wf_id).position["node"] == "await_outcome"
    ex = ex_of(w)
    calls: list[str] = []
    real = ex._run

    async def counted(engine, wf_id):
        calls.append(wf_id)
        await real(engine, wf_id)

    monkeypatch.setattr(ex, "_run", counted)
    before_saves, before_rows = await n_saves(w, d.wf_id), counts(w.core)
    task = w.core.get_task(d.task_id)
    for _ in range(5):
        out = await w.engine.start_waiting_step(task)
        assert isinstance(out, StartWaiting) and out.cause == "account"
    await w.settle()
    assert calls == []
    assert w.step(review.id).state == "waiting_capacity"
    assert await n_saves(w, d.wf_id) == before_saves
    assert counts(w.core) == before_rows


# --- 10 -----------------------------------------------------------------------


async def test_a_recursion_error_is_logged_and_the_next_kick_continues(
    lg, monkeypatch, caplog
):
    w = lg
    d = lg_stack(w)
    monkeypatch.setattr(gx, "RECURSION_LIMIT", 1)
    with caplog.at_level(logging.ERROR):
        await w.advance(d.wf_id)
    assert "did not settle within 1 graph steps" in caplog.text
    assert w.question(d.wf_id) is None and failed_steps(w, d.wf_id) == []
    monkeypatch.setattr(gx, "RECURSION_LIMIT", 50)
    await w.advance(d.wf_id)
    assert w.step(d.first_step_id).state == "running"
    assert len(runs_of_step(w, d.first_step_id)) == 1
    assert thread(w, d.wf_id).position["node"] == "await_outcome"


# --- 11, 17 -------------------------------------------------------------------


def _lg_config(config):
    delivery = config.settings.delivery.model_copy(update={"executor": "langgraph"})
    config.settings = config.settings.model_copy(update={"delivery": delivery})
    return config


def _last_acceptance(db: Path, *, immutable: bool = True) -> dict | None:
    """The newest executor.acceptance event; `immutable`: as the doctor reads
    it (the main file only, never the WAL)."""
    conn = (
        sqlite3.connect(f"file:{db}?immutable=1", uri=True)
        if immutable
        else (sqlite3.connect(db))
    )
    try:
        row = conn.execute(
            "SELECT data_json FROM events WHERE kind = ? ORDER BY id DESC LIMIT 1",
            (acceptance.EVENT_KIND,),
        ).fetchone()
    finally:
        conn.close()
    return json.loads(row[0]) if row else None


def test_the_app_opens_closes_and_reopens_the_store(config):
    config = _lg_config(config)
    seen = []
    for _ in range(2):
        app, _manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
        engine = app.state.engine
        with TestClient(app):
            status = engine.executor_status["langgraph"]
            assert status.passed, status.reason
            ex = engine._executors["langgraph"]
            store = ex.store
            assert store is not None and store.path == saves.saves_path(config.settings)
            # 17: the doctor's immutable read sees this start's event
            event = _last_acceptance(config.settings.db_path)
            assert event is not None and event["passed"] is True
            assert event["at"] == status.at
            seen.append(status.at)
        assert ex.store is None  # engine.stop() closed it
        with pytest.raises((ValueError, sqlite3.ProgrammingError)):
            asyncio.run(store.quick_check())  # aiosqlite: the connection is closed
    assert saves.saves_path(config.settings).exists()


def test_a_saver_factory_reaches_the_store(config):
    config = _lg_config(config)
    made = []

    class Saver(AsyncSqliteSaver):
        def __init__(self, conn, **kw):
            made.append(conn)
            super().__init__(conn, **kw)

    app, _manager = build(
        config, runtimes={"claude": FakeRuntime()}, environ={}, saver_factory=Saver
    )
    with TestClient(app):
        store = app.state.engine._executors["langgraph"].store
        assert isinstance(store.saver, Saver) and len(made) == 1


def test_python_with_nothing_pinned_starts_no_langgraph(config, monkeypatch):
    called = []

    async def spy(*a, **k):
        called.append(a)
        raise AssertionError("acceptance ran")

    monkeypatch.setattr(acceptance, "run_acceptance", spy)
    app, _manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    with TestClient(app):
        engine = app.state.engine
        status = engine.executor_status["langgraph"]
        assert not status.passed and status.reason == acceptance.NOT_STARTED
        assert "langgraph" not in engine._executors
    assert called == []
    assert not saves.saves_path(config.settings).exists()
    assert _last_acceptance(config.settings.db_path, immutable=False) is None


PROBE = """
import json, sys
from pathlib import Path
from fastapi.testclient import TestClient
from switchboard.app import build
from switchboard.config import AccountConfig, Config, RepoConfig, Settings
from switchboard.runtimes.fake import FakeRuntime
tmp = Path(sys.argv[1])
config = Config(
    settings=Settings(db_path=tmp / "sb.db", worktree_root=tmp / "wt",
                      tailscale_login="me@example.com", dashboard_dir=tmp / "nd"),
    accounts=[AccountConfig(alias="claude-a", provider="claude",
                            config_dir=tmp / "ca")],
    repos=[RepoConfig(alias="app", path=tmp / "repo")],
)
app, _ = build(config, runtimes={"claude": FakeRuntime()}, environ={})
with TestClient(app):
    pass
roots = ("langgraph", "langchain_core", "langsmith", "aiosqlite", "ormsgpack")
print(json.dumps(sorted(m for m in sys.modules if m.split(".")[0] in roots)))
"""


def test_python_with_nothing_pinned_imports_no_langgraph_module(tmp_path):
    out = subprocess.run(
        [sys.executable, "-c", PROBE, str(tmp_path)],
        capture_output=True, text=True, check=True, timeout=120,
    )  # fmt: skip
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []
    assert not (tmp_path / "graph-saves.sqlite").exists()


# --- 12 -----------------------------------------------------------------------


async def test_x1_a_finish_closes_the_task_inside_its_node(lg):
    w = lg
    d = lg_stack(w, prs=(11,))  # one PR: its review, then the finish
    await w.advance(d.wf_id)
    await asyncio.wait_for(reviewed(w, d.first_step_id), 30)
    assert records.get_workflow(w.core, d.wf_id).status == "completed"
    assert w.core.get_task(d.task_id).status == "done"
    t = thread(w, d.wf_id)
    assert t.position["node"] == "__end__" and t.diverged == 0
    assert w.engine._waiting.get(d.wf_id) in (None, "completed")


async def test_x1_a_kick_spawned_inside_a_node_waits_for_the_invocation(
    lg, monkeypatch
):
    w = lg
    d = lg_stack(w)
    await w.advance(d.wf_id)  # PR 11's review run is running
    ex = ex_of(w)
    inflight, peak, calls = [0], [0], [0]
    real = ex._run

    async def counted(engine, wf_id):
        inflight[0] += 1
        calls[0] += 1
        peak[0] = max(peak[0], inflight[0])
        try:
            await real(engine, wf_id)
        finally:
            inflight[0] -= 1

    async def broken_read(view, step):
        raise RuntimeError("the reader broke")

    monkeypatch.setattr(ex, "_run", counted)
    # ReadOutput raises inside the review_pr node: fail_unexpected ->
    # fail_step stops the idle run -> run_stopped -> a kick spawned inside
    # the node.
    monkeypatch.setattr(stack_of(w).kind.steps, "read", broken_read)
    await asyncio.wait_for(reviewed(w, d.first_step_id), 30)
    run = w.run_of(d.first_step_id)
    assert w.core.get_run(run.id).status == "stopped"  # fail_step stopped it
    q = w.question(d.wf_id)
    assert q is not None and q.body["error_kind"] == "internal"
    assert calls[0] >= 2 and peak[0] == 1
    questions = w.core.conn.execute(
        "SELECT COUNT(*) FROM workflow_questions WHERE workflow_id = ?",
        (d.wf_id,),
    ).fetchone()[0]
    assert questions == 1
    assert thread(w, d.wf_id).position["interrupt"]["question_id"] == q.id


# --- 13 -----------------------------------------------------------------------


# M5 wave review fix (finding 4): a busy hold is resumed only once the
# workspace is free (read without writing), so a busy timer's kick costs no
# node execution and no save on LangGraph while the holder holds; the Python
# twin still retries its start per kick (M4, unchanged). Both start once the
# holder released.
async def test_x2_a_busy_workspace_retries_once_per_kick(lg, monkeypatch):
    """The first kick tries the start once, as M4's `_advance` does, and
    parks after one node; while the holder holds, each busy timer's kick
    reads the reservation, re-arms the timer and resumes nothing (no node,
    no save, no Core row); the Python twin retries its start per kick. Once
    the holder released, both start their step once."""
    w = lg
    d = lg_stack(w, prs=(11,))
    py = py_stack(w, prs=(12,))
    performed: dict[str, list[str]] = {d.wf_id: [], py.wf_id: []}
    real = w.engine._perform

    async def counted(view, action):
        performed[view.workflow.id].append(type(action).__name__)
        await real(view, action)

    monkeypatch.setattr(w.engine, "_perform", counted)
    for x in (d, py):
        assert w.core.claim_workspace(x.task_id, holder="test")
        await w.advance(x.wf_id)
    assert performed[d.wf_id] == performed[py.wf_id]
    assert set(performed[d.wf_id]) == {"StartAgentStep"}
    first = list(performed[d.wf_id])
    assert "workspace busy" in w.engine.waiting_reason(d.wf_id)
    assert thread(w, d.wf_id).position["interrupt"]["key"][0] == "hold"
    for _ in range(2):  # the busy timers fire while the holder still holds
        saves_before = await n_saves(w, d.wf_id)
        rows_before = counts(w.core)
        n = {k: len(v) for k, v in performed.items()}
        await w.fire_busy_timers()
        assert {k: len(v) - n[k] for k, v in performed.items()} == {
            d.wf_id: 0,
            py.wf_id: 1,
        }
        assert await n_saves(w, d.wf_id) == saves_before
        assert counts(w.core) == rows_before
        assert d.wf_id in w.engine._busy_timers  # re-armed: the release is seen
        assert w.step(d.first_step_id).state == "pending"
        assert "workspace busy" in w.engine.waiting_reason(d.wf_id)
        assert w.engine.waiting_reason(d.wf_id) == w.engine.waiting_reason(py.wf_id)
    for x in (d, py):
        assert w.core.release_workspace(x.task_id, run_id=None, reason="test")
    await w.fire_busy_timers()
    for x in (d, py):
        assert w.step(x.first_step_id).state == "running"
        assert len(runs_of_step(w, x.first_step_id)) == 1
        assert failed_steps(w, x.wf_id) == [] and w.question(x.wf_id) is None
    assert performed[d.wf_id] == [*first, "StartAgentStep"]  # the start, once
    # Python: the same, after its two busy retries
    assert performed[py.wf_id] == [*first, *["StartAgentStep"] * 3]


# end M5 wave review fix


# --- 16 -----------------------------------------------------------------------


async def test_not_found_inside_the_graph_is_logged_not_asked(lg, monkeypatch, caplog):
    w = lg
    d = lg_stack(w)
    real = w.engine.decide_for
    seen = [0]

    def decide(view):
        seen[0] += 1
        if seen[0] == 2:  # the router's decide, inside the graph
            raise NotFound(f"workflow {d.wf_id}")
        return real(view)

    monkeypatch.setattr(w.engine, "decide_for", decide)
    with caplog.at_level(logging.ERROR):
        await w.advance(d.wf_id)
    assert "not found" in caplog.text.lower()
    assert w.question(d.wf_id) is None and failed_steps(w, d.wf_id) == []
    monkeypatch.setattr(w.engine, "decide_for", real)
    await w.advance(d.wf_id)
    assert w.step(d.first_step_id).state == "running"
