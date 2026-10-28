"""M5 Task 9: the executor read models and the graph endpoint, over M4's shared
``world`` and ``stack_world`` (real Core, RunManager, DeliveryEngine, a real
git repo behind a bare "GitHub" remote, the fake gh, FakeRuntime workers),
served by the real ``api_router`` (its Tailscale and same-origin guards).
LangGraph worlds run ``delivery.executor: langgraph`` with a real graph saves
file in the state dir and ``await engine.start_executors()``.

031 Task 14: Deliver went with B, so the workflow read through these
models is a stack review created through the API (PR 13's agent
configuration opens its gate, Deliver's plan gate's stand-in).

Failure modes, written down before the code (plan Task 9, the brief):
1. a Python delivery's ``delivery.executor`` is anything but
   ``{name: python, version: null, reason: "setting"}`` with no thread, or
   building it, or ``/graph``, reads a graph save (``LangGraphExecutor.history``
   is patched to fail the test), loads the LangGraph executor or creates a
   ``graph_threads`` row; a daemon that serves only Python imports LangGraph
   through the new modules;
2. a LangGraph delivery at the plan gate does not show ``node:
   await_outcome``, ``waiting_on.question_id`` = the gate's id and
   ``diverged: 0``, or its model carries anything beyond ids and names;
3. ``/graph`` does not list the phases and the four special nodes in order
   with their declared edges, returns more than 50 history points, a point
   without its ``save_id``, or a point carrying the save's contents (the
   pause payload, a timestamp, a state value) instead of ids and positions;
4. an unavailable executor (acceptance failed, never started, a graph version
   this daemon lacks) still reads ``available: true``, hides the reason, or
   ``/graph`` reads saves of an executor that is not there;
5. a cancelled LangGraph workflow shows a live node because ``graph_threads``
   was never told (X3): ``node: "__end__"`` whatever the row says, and no
   ``waiting_on``;
6. ``GET /api/executor`` omits the setting, what new admissions get or why,
   an acceptance check, or the "not started" state (an empty list), or opens,
   creates or reads the saves file when there is no open store;
7. a stack review's ``StackSnapshotOut.executor`` is not filled (or the stack
   task gets a ``delivery``);
8. the OpenAPI document is stale (tests/test_openapi.py) or lacks the routes
   and models;
9. the routes skip the Tailscale guard, accept a write, are sync ``def``s,
   write a row on a read, answer with the engine off other than 409, or
   answer an unknown workflow other than 404.
"""

import inspect
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from switchboard.web import executor_api
from switchboard.web.api import api_router, install_error_handlers
from switchboard.workflow import records, transitions
from switchboard.workflow.graph import acceptance, deps
from switchboard.workflow.graph import executor as gx
from tests import workflow_fixtures

deps.require_langgraph()

world = workflow_fixtures.world
stack_world = workflow_fixtures.stack_world

H = {"Tailscale-User-Login": "me@example.com"}
SLUG = "octo/app"
URLS = [f"https://github.com/{SLUG}/pull/{n}" for n in (11, 12, 13)]
EXECUTOR_KEYS = {
    "name", "version", "reason", "available", "thread_id", "node", "next",
    "waiting_on", "invocations", "diverged", "updated_at",
}  # fmt: skip
NODES = [
    "stack_gate", "review_pr", "review_combined",
    "await_outcome", "failure", "finish", "close",
]  # fmt: skip
TABLES = (
    "tasks", "workflows", "workflow_steps", "workflow_questions", "events",
    "runs", "graph_threads",
)  # fmt: skip


def make_app(w, *, engine=True) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(
        api_router(w.manager, engine=w.engine if engine else None), prefix="/api"
    )
    return app


@pytest.fixture
async def api(world):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=make_app(world)),
        base_url="http://sb",
        headers=H,
    ) as client:
        yield client


@pytest.fixture
async def api_off(world, monkeypatch):
    # api_router falls back to the manager's guard when it is an engine
    monkeypatch.setattr(world.manager, "workflow_guard", object())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=make_app(world, engine=False)),
        base_url="http://sb",
        headers=H,
    ) as client:
        yield client


def use_setting(w, executor: str) -> None:
    cfg = w.config
    delivery = cfg.settings.delivery.model_copy(update={"executor": executor})
    cfg.settings = cfg.settings.model_copy(update={"delivery": delivery})


async def go_langgraph(w) -> None:
    use_setting(w, "langgraph")
    await w.engine.start_executors(env={})
    status = w.engine.executor_status["langgraph"]
    assert status.passed, status.reason


def counts(core) -> dict[str, int]:
    return {
        t: core.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES
    }


async def at_gate(api, sw):
    """A stack review created through the API (admitted by the setting in
    force): PR 13's agent configuration raises its gate (031 Task 14: was a
    delivery at its plan gate)."""
    r = await api.post("/api/stack-reviews", json={"prs": URLS})
    assert r.status_code == 201, r.text
    await sw.w.settle()
    snap = r.json()["snapshot"]
    q = sw.w.question(snap["workflow_id"])
    assert q is not None and q.body["gate"] == "stack_config"
    return snap["task_id"], snap["workflow_id"], q


async def delivery(api, wf_id: str) -> dict:
    r = await api.get(f"/api/workflows/{wf_id}")
    assert r.status_code == 200, r.text
    return r.json()


# --- 1 ------------------------------------------------------------------------


async def test_a_python_workflow_is_python_and_reads_no_save(
    api, stack_world, monkeypatch
):
    world = stack_world.w

    def read_a_save(*_a, **_k):
        raise AssertionError("a Python workflow's read model read a graph save")

    monkeypatch.setattr(gx.LangGraphExecutor, "history", read_a_save)
    _, wf_id, _ = await at_gate(api, stack_world)
    d = await delivery(api, wf_id)
    assert d["executor"] == {
        "name": "python", "version": None, "reason": "setting", "available": True,
        "thread_id": None, "node": None, "next": [], "waiting_on": None,
        "invocations": 0, "diverged": 0, "updated_at": None,
    }  # fmt: skip
    g = (await api.get(f"/api/workflows/{wf_id}/graph")).json()
    assert g["graph"] == "python" and g["history"] == []
    assert g["position"] == d["executor"]
    # the recipe's phases are drawn for display (STACK_V1), then the specials
    assert [n["name"] for n in g["nodes"]] == NODES
    assert "langgraph" not in world.engine._executors
    rows = world.core.conn.execute("SELECT COUNT(*) FROM graph_threads").fetchone()
    assert rows[0] == 0


async def test_a_manual_task_detail_keeps_its_shape(api, world):
    t = world.core.create_task("manual", "app")
    d = (await api.get(f"/api/tasks/{t.id}")).json()
    assert d["delivery"] is None and "executor" not in d


def test_serving_python_imports_no_langgraph():
    code = (
        "import sys\n"
        "import switchboard.web.api, switchboard.web.executor_api\n"
        "import switchboard.workflow.graph.observe\n"
        "bad = sorted(m for m in sys.modules if m.split('.')[0] in"
        " ('langgraph', 'langchain_core', 'langgraph_checkpoint', 'aiosqlite'))\n"
        "assert not bad, bad\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr


# --- 2 ------------------------------------------------------------------------


async def test_a_langgraph_workflow_at_its_gate(api, stack_world):
    world = stack_world.w
    await go_langgraph(world)
    _, wf_id, q = await at_gate(api, stack_world)
    ex = (await delivery(api, wf_id))["executor"]
    assert set(ex) == EXECUTOR_KEYS
    assert (ex["name"], ex["version"], ex["reason"]) == (
        "langgraph", "review_stack/1", "setting",
    )  # fmt: skip
    assert ex["available"] is True and ex["thread_id"] == wf_id
    assert ex["node"] == "await_outcome" and ex["next"] == ["await_outcome"]
    assert ex["waiting_on"]["question_id"] == q.id
    assert ex["waiting_on"]["reason"] == world.engine.waiting_reason(wf_id)
    assert ex["waiting_on"]["step_id"] == world.open_step(wf_id).id
    assert ex["diverged"] == 0 and ex["invocations"] >= 1
    assert ex["updated_at"] == records.graph_thread(world.core, wf_id).updated_at
    # the same model on the graph endpoint
    g = (await api.get(f"/api/workflows/{wf_id}/graph")).json()
    assert g["position"] == ex and g["graph"] == "review_stack/1"


async def test_a_divergence_shows_its_count(api, stack_world):
    world = stack_world.w
    await go_langgraph(world)
    _, wf_id, _ = await at_gate(api, stack_world)
    transitions.mark_diverged(
        world.core, wf_id, src="stack_gate", dst="review_combined", step_id=None,
        action="X",
    )  # fmt: skip
    assert (await delivery(api, wf_id))["executor"]["diverged"] == 1


# --- 3 ------------------------------------------------------------------------


async def test_graph_lists_nodes_edges_and_history(api, stack_world):
    world = stack_world.w
    await go_langgraph(world)
    _, wf_id, q = await at_gate(api, stack_world)
    await world.answer(q.id, {"action": "allow"})  # more saves: PR 11's review
    g = (await api.get(f"/api/workflows/{wf_id}/graph")).json()
    assert set(g) == {"graph", "nodes", "position", "history"}
    assert [n["name"] for n in g["nodes"]] == NODES
    kinds = {n["name"]: n["kind"] for n in g["nodes"]}
    assert [kinds[n] for n in NODES] == ["phase"] * 3 + [
        "await", "failure", "finish", "close",
    ]  # fmt: skip
    edges = {n["name"]: n["edges"] for n in g["nodes"]}
    assert edges["stack_gate"] == ["review_pr"]
    assert edges["review_pr"] == ["review_pr", "review_combined"]  # in node order
    assert edges["review_combined"] == []
    # an answer can open any step: await_outcome reaches every other node
    assert edges["await_outcome"] == [n for n in NODES if n != "await_outcome"]
    assert edges["failure"] == edges["finish"] == edges["close"] == []
    assert set(edges) == set(NODES)
    hist = g["history"]
    assert 2 <= len(hist) <= 50
    assert all(set(p) == {"node", "step_id", "save_id", "next"} for p in hist)
    assert all(p["save_id"] for p in hist)
    assert len({p["save_id"] for p in hist}) == len(hist)
    live = records.graph_thread(world.core, wf_id).position
    assert hist[0]["save_id"] == live["save_id"]  # newest first
    assert hist[0]["node"] == "await_outcome"
    # ids and positions only: nothing of a pause payload or a timestamp
    text = json.dumps(hist)
    assert q.id not in text and "kick" not in text and '"at"' not in text


async def test_history_is_capped_at_fifty_and_asked_for_fifty(
    api, stack_world, monkeypatch
):
    await go_langgraph(stack_world.w)
    _, wf_id, _ = await at_gate(api, stack_world)
    asked: list[int] = []

    async def many(self, wf, limit=50):
        asked.append(limit)
        return [
            {"node": "build", "next": ["freeze"], "save_id": f"s{n}", "step_id": None,
             "interrupt": {"secret": "x"}, "at": "t"}
            for n in range(120)
        ]  # fmt: skip

    monkeypatch.setattr(gx.LangGraphExecutor, "history", many)
    g = (await api.get(f"/api/workflows/{wf_id}/graph")).json()
    assert asked == [50] and len(g["history"]) == 50
    assert g["history"][0] == {
        "node": "build", "step_id": None, "save_id": "s0", "next": ["freeze"],
    }  # fmt: skip
    assert "secret" not in json.dumps(g)


async def test_an_unreadable_history_is_empty_not_a_500(
    api, stack_world, monkeypatch
):
    await go_langgraph(stack_world.w)
    _, wf_id, _ = await at_gate(api, stack_world)

    async def broken(self, wf, limit=50):
        raise RuntimeError("saves are corrupt")

    monkeypatch.setattr(gx.LangGraphExecutor, "history", broken)
    r = await api.get(f"/api/workflows/{wf_id}/graph")
    assert r.status_code == 200 and r.json()["history"] == []
    assert r.json()["position"]["node"] == "await_outcome"  # Core's row


# --- 4 ------------------------------------------------------------------------


async def test_a_failed_acceptance_is_unavailable_with_its_reason(
    api, stack_world, monkeypatch
):
    world = stack_world.w
    await go_langgraph(world)
    _, wf_id, q = await at_gate(api, stack_world)

    def no_history(*_a, **_k):
        raise AssertionError("saves read for an unavailable executor")

    check = acceptance.AcceptanceCheck("graph saves", False, "disk is full", "free")
    bad = acceptance.Acceptance((check,), at="2026-10-06T00:00:00Z")
    world.engine.executor_status["langgraph"] = bad
    monkeypatch.setattr(gx.LangGraphExecutor, "history", no_history)
    ex = (await delivery(api, wf_id))["executor"]
    assert ex["available"] is False and ex["name"] == "langgraph"
    assert ex["reason"] == "setting"  # why it was chosen at admission
    assert "disk is full" in ex["waiting_on"]["reason"]
    assert ex["waiting_on"]["question_id"] == q.id
    g = (await api.get(f"/api/workflows/{wf_id}/graph")).json()
    assert g["history"] == [] and g["position"]["available"] is False
    assert g["graph"] == "review_stack/1"


async def test_an_executor_that_never_started_is_unavailable(api, stack_world):
    def lg_admit(*a, **k):
        return real(*a, **k, executor="langgraph", executor_version="review_stack/1",
                    executor_reason="setting")  # fmt: skip

    real = transitions.admit_tx
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(transitions, "admit_tx", lg_admit)
        d = stack_world.admit()
    ex = (await delivery(api, d.wf_id))["executor"]
    assert ex["available"] is False and ex["thread_id"] is None
    assert ex["node"] is None and ex["next"] == []
    # M5 final fix B: the reason said once (P2-3)
    assert ex["waiting_on"]["reason"] == (
        "the LangGraph executor is unavailable: not started; "
        "see `switchboard doctor` (executor)"
    )
    # end M5 final fix B


async def test_a_graph_version_this_daemon_lacks_is_unavailable(api, stack_world):
    world = stack_world.w
    await go_langgraph(world)
    _, wf_id, _ = await at_gate(api, stack_world)
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE workflows SET executor_version = 'review_stack/9' WHERE id = ?",
            (wf_id,),
        )
    d = await delivery(api, wf_id)
    assert d["executor"]["available"] is False
    assert d["executor"]["version"] == "review_stack/9"
    reason = d["executor"]["waiting_on"]["reason"]
    assert "review_stack/9 is not in this daemon" in reason
    g = (await api.get(f"/api/workflows/{wf_id}/graph")).json()
    assert g["graph"] == "review_stack/9" and g["nodes"] == [] and g["history"] == []


# --- 5 ------------------------------------------------------------------------


async def test_a_cancelled_langgraph_workflow_is_at_the_end(api, stack_world):
    world = stack_world.w
    await go_langgraph(world)
    task_id, wf_id, _ = await at_gate(api, stack_world)
    await world.manager.close_task(task_id, "cancelled")
    await world.settle()
    assert records.get_workflow(world.core, wf_id).status == "cancelled"
    # whatever graph_threads says: put a live-looking position back
    live = {
        "node": "await_outcome",
        "next": ["await_outcome"],
        "interrupt": {"reason": "x", "question_id": "q_old"},
    }
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE graph_threads SET position_json = ? WHERE workflow_id = ?",
            (json.dumps(live), wf_id),
        )
    ex = (await delivery(api, wf_id))["executor"]
    assert ex["node"] == "__end__" and ex["next"] == []
    assert ex["waiting_on"] is None
    assert ex["name"] == "langgraph" and ex["version"] == "review_stack/1"
    g = (await api.get(f"/api/workflows/{wf_id}/graph")).json()
    assert g["position"]["node"] == "__end__"


async def test_an_ended_thread_reads_the_end_from_its_row(api, stack_world):
    world = stack_world.w
    await go_langgraph(world)
    task_id, wf_id, _ = await at_gate(api, stack_world)
    await world.manager.close_task(task_id, "cancelled")
    await world.settle()
    ex = (await delivery(api, wf_id))["executor"]
    assert ex["node"] == "__end__" and ex["thread_id"] == wf_id


# --- 6 ------------------------------------------------------------------------


async def test_executor_status_on_a_langgraph_daemon(api, world):
    await go_langgraph(world)
    r = await api.get("/api/executor")
    assert r.status_code == 200, r.text
    s = r.json()
    assert set(s) == {
        "setting", "new_admissions", "reason", "acceptance", "saves_bytes",
    }  # fmt: skip
    assert (s["setting"], s["new_admissions"], s["reason"]) == (
        "langgraph", "langgraph", "setting",
    )  # fmt: skip
    assert s["acceptance"] and all(set(c) == {"name", "ok", "detail", "fix"}
                                   for c in s["acceptance"])  # fmt: skip
    assert all(c["ok"] for c in s["acceptance"])
    live = world.engine.executor_status["langgraph"]
    assert [c["name"] for c in s["acceptance"]] == [c.name for c in live.checks]
    assert isinstance(s["saves_bytes"], int) and s["saves_bytes"] > 0


async def test_executor_status_when_acceptance_failed(api, world):
    use_setting(world, "langgraph")
    world.engine.executor_status["langgraph"] = acceptance.Acceptance(
        (
            acceptance.AcceptanceCheck("langgraph", True, "pinned"),
            acceptance.AcceptanceCheck("graph saves", False, "no space", "free disk"),
        ),
        at="2026-10-06T00:00:00Z",
    )
    s = (await api.get("/api/executor")).json()
    assert s["setting"] == "langgraph" and s["new_admissions"] == "python"
    assert s["reason"] == "langgraph unavailable: graph saves: no space"
    assert s["acceptance"] == [
        {"name": "langgraph", "ok": True, "detail": "pinned", "fix": ""},
        {"name": "graph saves", "ok": False, "detail": "no space", "fix": "free disk"},
    ]
    assert s["saves_bytes"] is None


async def test_executor_status_not_started(api, world):
    s = (await api.get("/api/executor")).json()
    assert (s["setting"], s["new_admissions"], s["reason"]) == (
        "python", "python", "setting",
    )  # fmt: skip
    assert s["acceptance"] == [] and s["saves_bytes"] is None
    use_setting(world, "langgraph")  # chosen, but never started
    s = (await api.get("/api/executor")).json()
    assert (s["setting"], s["new_admissions"]) == ("langgraph", "python")
    assert s["reason"] == "langgraph unavailable: not started"
    assert s["acceptance"] == []
    # nothing was opened or created to answer
    state_dir = world.config.settings.db_path.parent
    assert not list(Path(state_dir).glob("graph-saves*"))


# --- 7 ------------------------------------------------------------------------


@pytest.fixture
async def stack_api(stack_world):
    w = stack_world.w
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=make_app(w)),
        base_url="http://sb",
        headers=H,
    ) as client:
        yield client


async def test_a_python_stack_review_carries_its_executor(stack_api, stack_world):
    w = stack_world.w
    r = await stack_api.post("/api/stack-reviews", json={"prs": URLS})
    assert r.status_code == 201, r.text
    await w.settle()
    snap = r.json()["snapshot"]
    assert snap["executor"] == {
        "name": "python", "version": None, "reason": "setting", "available": True,
        "thread_id": None, "node": None, "next": [], "waiting_on": None,
        "invocations": 0, "diverged": 0, "updated_at": None,
    }  # fmt: skip
    got = (await stack_api.get(f"/api/stack-reviews/{r.json()['id']}")).json()
    assert got["snapshot"]["executor"] == snap["executor"]
    d = (await stack_api.get(f"/api/tasks/{snap['task_id']}")).json()
    assert d["delivery"] is None and "executor" not in d
    g = (await stack_api.get(f"/api/workflows/{snap['workflow_id']}/graph")).json()
    assert g["graph"] == "python"
    assert [n["name"] for n in g["nodes"]] == [
        "stack_gate", "review_pr", "review_combined",
        "await_outcome", "failure", "finish", "close",
    ]  # fmt: skip
    edges = {n["name"]: n["edges"] for n in g["nodes"]}
    assert edges["review_pr"] == ["review_pr", "review_combined"]


async def test_a_langgraph_stack_review_carries_its_executor(stack_api, stack_world):
    w = stack_world.w
    await go_langgraph(w)
    r = await stack_api.post("/api/stack-reviews", json={"prs": URLS})
    assert r.status_code == 201, r.text
    first = r.json()["snapshot"]["executor"]  # at creation: pinned, not yet run
    assert (first["name"], first["version"]) == ("langgraph", "review_stack/1")
    await w.settle()
    got = await stack_api.get(f"/api/stack-reviews/{r.json()['id']}")
    snap = got.json()["snapshot"]
    ex = snap["executor"]
    assert (ex["name"], ex["version"], ex["reason"]) == (
        "langgraph", "review_stack/1", "setting",
    )  # fmt: skip
    assert ex["available"] is True and ex["thread_id"] == snap["workflow_id"]
    assert ex["node"] == "await_outcome"
    q = w.question(snap["workflow_id"])
    assert ex["waiting_on"]["question_id"] == q.id == snap["question_id"]
    d = (await stack_api.get(f"/api/tasks/{snap['task_id']}")).json()
    assert d["delivery"] is None  # the executor is on the snapshot, not here
    g = (await stack_api.get(f"/api/workflows/{snap['workflow_id']}/graph")).json()
    assert g["graph"] == "review_stack/1" and g["position"] == ex
    assert [n["name"] for n in g["nodes"]][:3] == [
        "stack_gate", "review_pr", "review_combined",
    ]  # fmt: skip
    assert g["history"] and g["history"][0]["node"] == "await_outcome"


# --- 8 ------------------------------------------------------------------------


def test_openapi_has_the_routes_and_models():
    from switchboard.openapi import export_schema

    doc = export_schema()
    assert "get" in doc["paths"]["/api/executor"]
    assert "get" in doc["paths"]["/api/workflows/{wf_id}/graph"]
    schemas = doc["components"]["schemas"]
    for name in (
        "ExecutorOut", "WaitingOnOut", "GraphOut", "GraphNodeOut", "GraphPointOut",
        "ExecutorStatusOut", "AcceptanceCheckOut",
    ):  # fmt: skip
        assert name in schemas, name
    assert "executor" in schemas["DeliveryOut"]["properties"]
    assert "executor" in schemas["StackSnapshotOut"]["properties"]
    assert "executor" not in schemas["TaskDetailOut"]["properties"]


# --- 9 ------------------------------------------------------------------------


async def test_the_routes_keep_the_guards_and_write_nothing(api, stack_world):
    world = stack_world.w
    await go_langgraph(world)
    _, wf_id, _ = await at_gate(api, stack_world)
    paths = ["/api/executor", f"/api/workflows/{wf_id}/graph"]
    before = counts(world.core)
    for path in paths:
        assert (await api.get(path)).status_code == 200
        r = await api.get(path, headers={"Tailscale-User-Login": "x"})
        assert r.status_code == 403
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=make_app(world)), base_url="http://sb"
        ) as bare:  # no login header at all
            assert (await bare.get(path)).status_code == 403
        for method in ("post", "put", "delete"):  # read-only: no write route
            cross = {"Sec-Fetch-Site": "cross-site"}
            r = await getattr(api, method)(path, headers=cross)
            assert r.status_code in (403, 405), (method, path, r.status_code)
    assert counts(world.core) == before


async def test_unknown_workflow_is_404_and_the_engine_off_is_409(
    api, api_off, stack_world
):
    assert (await api.get("/api/workflows/wf_nope/graph")).status_code == 404
    for path in ("/api/executor", "/api/workflows/wf_nope/graph"):
        r = await api_off.get(path)
        assert r.status_code == 409, (path, r.text)
    d = stack_world.admit()  # 031 Task 14: was a delivery
    assert (await api_off.get(f"/api/workflows/{d.wf_id}/graph")).status_code == 409
    # the engine-off workflow read still works and still names the executor
    ex = (await api_off.get(f"/api/workflows/{d.wf_id}")).json()["executor"]
    assert ex["name"] == "python" and ex["available"] is True
    assert ex["reason"] == "default"  # sw.admit() admits with admit_tx's default


def test_every_route_is_async():
    router = executor_api.executor_router(None, None)  # type: ignore[arg-type]
    routes = [r for r in router.routes if isinstance(r, APIRoute)]
    assert {r.path for r in routes} == {"/executor", "/workflows/{wf_id}/graph"}
    assert all(inspect.iscoroutinefunction(r.endpoint) for r in routes)
