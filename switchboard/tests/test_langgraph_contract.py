"""The LangGraph behaviour M5 relies on (spec §2-§5, revision X1-X2, S1), pinned
against the exact versions in deps.PINS. If an upgrade breaks one of these, M5's
lock, replay and resume reasoning no longer holds: do not upgrade without
re-running the parity pass (Task 12).

Failure modes (written before the code; each is pinned by a test below):
1. an interrupted node is not re-run from its start on resume (M5 keeps nodes
   side-effect free before ``interrupt``);
2. ``aget_state`` of an interrupted thread does not expose ``interrupts`` with
   our payload, or ``next`` is wrong;
3. ``Command(resume=…)`` on a thread with no pending interrupt silently re-runs
   a finished node;
4. ``durability="sync"`` does not persist the save before the next node starts;
5. a ``BaseException`` raised in a node leaves the previous save with ``next``
   other than that node (so ``ainvoke(None)`` would not replay it);
6. a sync node runs on the event loop thread (documents the actual thread);
7. the strict msgpack settings accept a ``pickle`` payload, or refuse
   LangGraph's own ``Interrupt``/``Command``;
8. an async conditional-edge function is not awaited on the loop thread;
9. two ``ainvoke`` calls on one thread interleave (documents why the executor
   needs its invocation lock);
10. importing or running ``langgraph`` sends a network request or enables
    tracing, even with a hostile LangSmith environment, once
    ``require_langgraph()`` has run;
11. (X1) a node and a router run in the invoking task (if they did,
    ``_wf_lock``'s task-identity re-entry would work without X1); and a task
    created inside a node does not inherit the node's contextvars (documents
    why ``ContextVar`` lock ownership was rejected);
12. (X2/§2.3) a re-run node's first ``interrupt()`` pauses again instead of
    returning the resume value;
13. (S1) the library's serializer, configured strictly, still revives a
    ``json``-tagged ``{"lc": …}`` row (documented; Task 4's ``strict_serde``
    refuses it);
14. (S1) ``AsyncSqliteSaver`` loads metadata with a serializer other than the
    injected one (recorded; Task 4 overrides it);
15. ``langchain-core`` below the 1.2.5 floor is installed
    (``test_dependency_licences.py``).
"""

import asyncio
import contextvars
import json
import os
import subprocess
import sys
import textwrap
import threading
from typing import TypedDict

import aiosqlite
import pytest

from switchboard.workflow.graph import deps

deps.require_langgraph()

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer  # noqa: E402
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402

# M5 Task 4: the contract runs against the store's strict serializer.
from switchboard.workflow.graph.saves import strict_serde  # noqa: E402


# UNUSED since Task 4: the stand-in used before saves.strict_serde existed.
def _fallback_strict_serde():
    return JsonPlusSerializer(
        pickle_fallback=False,
        allowed_json_modules=None,
        allowed_msgpack_modules=None,
    )


# end M5 Task 4


class S(TypedDict, total=False):
    n: int
    seen: str


class Boom(BaseException):
    pass


async def _saver(conn):
    saver = AsyncSqliteSaver(conn, serde=strict_serde())
    await saver.setup()
    return saver


async def _graph(conn, entered, *, crash_in_b=False):
    async def a(state):
        entered.append("a")
        return {"n": state.get("n", 0) + 1}

    async def b(state):
        entered.append("b")
        if crash_in_b:
            raise Boom()
        got = interrupt({"key": ["k"], "question_id": "q_1"})
        return {"seen": got["cause"]}

    g = StateGraph(S)
    g.add_node("a", a)
    g.add_node("b", b)
    g.add_edge(START, "a")
    g.add_edge("a", "b")
    g.add_edge("b", END)
    return g.compile(checkpointer=await _saver(conn))


CFG = {"configurable": {"thread_id": "t"}}


async def test_interrupt_reports_payload_and_resume_reruns_the_node_from_its_start():
    entered: list[str] = []
    async with aiosqlite.connect(":memory:") as conn:
        g = await _graph(conn, entered)
        await g.ainvoke({"n": 0}, CFG, durability="sync")
        snap = await g.aget_state(CFG)
        assert snap.next == ("b",)  # failure mode 2
        assert [i.value for i in snap.interrupts] == [
            {"key": ["k"], "question_id": "q_1"}
        ]
        out = await g.ainvoke(Command(resume={"cause": "kick"}), CFG, durability="sync")
        assert out["seen"] == "kick"
        assert entered == ["a", "b", "b"]  # failure mode 1: re-run from the start
        done = await g.aget_state(CFG)
        assert done.next == () and done.interrupts == ()


async def test_a_base_exception_leaves_the_node_pending_and_none_replays_it():
    entered: list[str] = []
    async with aiosqlite.connect(":memory:") as conn:
        g = await _graph(conn, entered, crash_in_b=True)
        with pytest.raises(Boom):
            await g.ainvoke({"n": 0}, CFG, durability="sync")
        snap = await g.aget_state(CFG)
        assert snap.values["n"] == 1  # failure mode 4: a's save is durable
        assert snap.next == ("b",)  # failure mode 5
        g2 = await _graph(conn, entered)  # "after the restart": no crash
        await g2.ainvoke(None, CFG, durability="sync")
        assert entered == ["a", "b", "b"]


async def test_resume_without_a_pending_interrupt_does_not_rerun_finished_nodes():
    entered: list[str] = []
    async with aiosqlite.connect(":memory:") as conn:
        g = await _graph(conn, entered)
        await g.ainvoke({"n": 0}, CFG, durability="sync")
        await g.ainvoke(Command(resume={"cause": "kick"}), CFG, durability="sync")
        before = list(entered)
        saves = len([s async for s in g.checkpointer.alist(CFG)])
        # failure mode 3: observed in 1.0.10 as a no-op that returns the final
        # values and writes no save; never a re-run of a or b
        out = await g.ainvoke(
            Command(resume={"cause": "again"}), CFG, durability="sync"
        )
        assert out == {"n": 1, "seen": "kick"}
        assert entered == before
        assert len([s async for s in g.checkpointer.alist(CFG)]) == saves


async def test_a_resume_on_a_thread_without_a_save_starts_the_graph():
    """Failure mode 3b (found against 1.0.10, not in the plan): a resume sent
    to a thread with no save is not refused; it runs the graph from START up
    to the first interrupt. The executor therefore resumes only a thread whose
    ``aget_state`` shows a pending interrupt, inside its invocation lock."""
    entered: list[str] = []
    async with aiosqlite.connect(":memory:") as conn:
        g = await _graph(conn, entered)
        out = await g.ainvoke(Command(resume={"cause": "forged"}), CFG)
        assert entered == ["a", "b"]
        assert out["n"] == 1 and "seen" not in out
        assert [i.value for i in out["__interrupt__"]] == [
            {"key": ["k"], "question_id": "q_1"}
        ]


async def test_sync_nodes_run_off_the_loop_thread_and_async_routers_on_it():
    loop_thread = threading.get_ident()
    where: dict[str, int] = {}

    def sync_node(state):
        where["sync"] = threading.get_ident()
        return {"n": 1}

    async def route(state):
        where["route"] = threading.get_ident()
        return END

    g = StateGraph(S)
    g.add_node("s", sync_node)
    g.add_edge(START, "s")
    g.add_conditional_edges("s", route, [END])
    await g.compile().ainvoke({"n": 0})
    assert where["route"] == loop_thread  # failure mode 8
    # failure mode 6, documented: why sync nodes are banned
    assert where["sync"] != loop_thread


async def test_nodes_and_routers_run_in_child_tasks_that_inherit_contextvars():
    probe: contextvars.ContextVar[str] = contextvars.ContextVar(
        "probe", default="unset"
    )
    invoker = asyncio.current_task()
    seen: dict[str, object] = {}

    async def node(state):
        seen["node_task"] = asyncio.current_task()
        seen["node_var"] = probe.get()

        async def child():
            return probe.get()

        seen["spawned_var"] = await asyncio.get_running_loop().create_task(child())
        return {"n": 1}

    async def route(state):
        seen["route_task"] = asyncio.current_task()
        return END

    g = StateGraph(S)
    g.add_node("x", node)
    g.add_edge(START, "x")
    g.add_conditional_edges("x", route, [END])
    probe.set("outer")
    await g.compile().ainvoke({"n": 0})
    # failure mode 11 (X1): a node is not the invoking task, so a lock the
    # invoker holds is not re-entrant inside it; the node takes it itself.
    assert seen["node_task"] is not invoker and seen["route_task"] is not invoker
    # ...and every task a node creates inherits its context, which is why lock
    # ownership in a ContextVar was rejected (session pumps would inherit it).
    assert seen["node_var"] == "outer" and seen["spawned_var"] == "outer"


async def test_a_rerun_node_returns_the_resume_value_and_a_new_node_pauses_again():
    entered: list[str] = []

    async def w1(state):
        entered.append("w1")
        got = interrupt({"key": ["one"]})
        return {"seen": got["cause"]}

    async def w2(state):
        entered.append("w2")
        interrupt({"key": ["two"]})
        return {}

    g = StateGraph(S)
    g.add_node("w1", w1)
    g.add_node("w2", w2)
    g.add_edge(START, "w1")
    g.add_edge("w1", "w2")
    g.add_edge("w2", END)
    async with aiosqlite.connect(":memory:") as conn:
        app = g.compile(checkpointer=await _saver(conn))
        await app.ainvoke({"n": 0}, CFG, durability="sync")
        await app.ainvoke(Command(resume={"cause": "kick"}), CFG, durability="sync")
        snap = await app.aget_state(CFG)
        # failure mode 12: the re-run's interrupt returned
        assert snap.values["seen"] == "kick"
        assert snap.next == ("w2",)
        assert [i.value for i in snap.interrupts] == [{"key": ["two"]}]
        assert entered == ["w1", "w1", "w2"]


async def test_concurrent_invocations_of_one_thread_are_not_serialised_by_langgraph():
    gate = asyncio.Event()
    entered: list[str] = []

    async def slow(state):
        entered.append("slow")
        await gate.wait()
        return {"n": state.get("n", 0) + 1}

    g = StateGraph(S)
    g.add_node("slow", slow)
    g.add_edge(START, "slow")
    g.add_edge("slow", END)
    async with aiosqlite.connect(":memory:") as conn:
        app = g.compile(checkpointer=await _saver(conn))
        t1 = asyncio.create_task(app.ainvoke({"n": 0}, CFG, durability="sync"))
        t2 = asyncio.create_task(app.ainvoke({"n": 0}, CFG, durability="sync"))
        # 035: wait for both to enter (a loaded machine overran 0.05 s); a
        # serialised second call never enters, so the wait ends and fails.
        for _ in range(500):
            if len(entered) == 2:
                break
            await asyncio.sleep(0.01)
        # failure mode 9: the invocation lock is required
        assert entered == ["slow", "slow"]
        gate.set()
        await asyncio.gather(t1, t2, return_exceptions=True)


def test_strict_settings_refuse_pickle_and_round_trip_langgraph_types():
    import pickle

    from langgraph.types import Interrupt

    serde = strict_serde()
    with pytest.raises(Exception):  # noqa: B017  failure mode 7 (any refusal)
        serde.loads_typed(("pickle", pickle.dumps(object())))
    value = {
        "i": Interrupt(value={"key": ["k"]}, id="x"),
        "c": Command(resume={"cause": "k"}),
    }
    back = serde.loads_typed(serde.dumps_typed(value))
    assert back["i"].value == {"key": ["k"]}
    assert back["c"].resume == {"cause": "k"}


def _library_serde():
    return JsonPlusSerializer(
        pickle_fallback=False, allowed_json_modules=None, allowed_msgpack_modules=None
    )


def test_the_library_serializer_revives_json_tagged_rows():
    """Failure mode 13, documented: the gap Task 4's strict_serde closes (S1).

    Observed with langgraph-checkpoint 4.0.1 and langchain-core 1.6.7: the
    ``json`` branch runs ``json.loads(object_hook=LC_REVIVER)``, a module-level
    ``langchain_core.load.Reviver()`` with the default ``allowed_objects="core"``
    and ``secrets_from_env=False``. An ``lc: 1`` constructor row for a core class
    becomes that class (under either its import path or its legacy
    ``langchain.schema`` id); an ``lc: 1`` secret row becomes ``None`` (no
    environment read); an ``lc: 1`` not-implemented row raises; an ``lc: 2``
    constructor row stays a dict because ``allowed_json_modules`` is ``None``.
    """
    from langchain_core.messages import HumanMessage

    library = _library_serde()

    def row(value) -> tuple[str, bytes]:
        return ("json", json.dumps(value).encode())

    for ident in (
        ["langchain_core", "messages", "HumanMessage"],
        ["langchain", "schema", "messages", "HumanMessage"],
    ):
        revived = library.loads_typed(
            row(
                {
                    "lc": 1,
                    "type": "constructor",
                    "id": ident,
                    "kwargs": {"content": "x"},
                }
            )
        )
        assert type(revived) is HumanMessage and revived.content == "x"
    secret = row({"lc": 1, "type": "secret", "id": ["HOME"]})
    assert library.loads_typed(secret) is None
    with pytest.raises(NotImplementedError):
        library.loads_typed(row({"lc": 1, "type": "not_implemented", "id": ["x"]}))
    lc2 = {"lc": 2, "type": "constructor", "id": ["os", "system"], "args": ["true"]}
    assert library.loads_typed(row(lc2)) == lc2


async def test_the_saver_loads_metadata_through_a_recorded_serializer():
    """Failure mode 14: name every serializer the pinned saver holds, so Task 4
    replaces each with the strict one.

    Observed with langgraph-checkpoint-sqlite 3.0.3: ``AsyncSqliteSaver`` holds
    two: ``serde`` (the injected one, kept as is) and ``jsonplus_serde``, a
    default ``JsonPlusSerializer()`` built in ``__init__``. The metadata column
    is written with ``json.dumps`` and read with plain ``json.loads`` (no
    reviver); ``jsonplus_serde`` is never called. A forged ``lc`` row in the
    metadata column therefore comes back as a plain dict.
    """
    async with aiosqlite.connect(":memory:") as conn:
        injected = strict_serde()
        saver = AsyncSqliteSaver(conn, serde=injected)
        await saver.setup()
        held = {k for k, v in vars(saver).items() if isinstance(v, JsonPlusSerializer)}
        assert held == {"serde", "jsonplus_serde"}
        assert saver.serde is injected and saver.jsonplus_serde is not injected

        class Unused:
            def __getattr__(self, name):
                raise AssertionError(f"jsonplus_serde.{name} was used")

        saver.jsonplus_serde = Unused()

        async def a(state):
            return {"n": 1}

        g = StateGraph(S)
        g.add_node("a", a)
        g.add_edge(START, "a")
        g.add_edge("a", END)
        app = g.compile(checkpointer=saver)
        await app.ainvoke({"n": 0}, CFG, durability="sync")
        forged = {
            "lc": 1,
            "type": "constructor",
            "kwargs": {"content": "x"},
            "id": ["langchain_core", "messages", "HumanMessage"],
        }
        await conn.execute(
            "UPDATE checkpoints SET metadata = ?", (json.dumps({"x": forged}),)
        )
        await conn.commit()
        got = await saver.aget_tuple(CFG)
        assert got.metadata == {"x": forged}
        listed = [t.metadata async for t in saver.alist(CFG)]
        assert listed and all(m == {"x": forged} for m in listed)
        assert (await app.aget_state(CFG)).values == {"n": 1}


def test_import_enables_no_tracing(monkeypatch):
    monkeypatch.delenv("LANGSMITH_TRACING", raising=False)
    deps.require_langgraph()

    assert os.environ["LANGSMITH_TRACING"] == "false"  # failure mode 10
    assert os.environ["LANGGRAPH_STRICT_MSGPACK"] == "true"


_HOSTILE_RUN = textwrap.dedent(
    """
    import asyncio, json, os, socket, sys, time

    attempts = []

    def guard(event, args):
        if event == "socket.connect":
            family, address = args[0].family, args[1]
            if family == socket.AF_UNIX or address[0] in ("127.0.0.1", "::1"):
                return
        elif event not in ("socket.getaddrinfo", "socket.gethostbyname",
                           "http.client.connect", "urllib.Request"):
            return
        attempts.append(event)
        raise ConnectionRefusedError(f"blocked by the contract test: {event}")

    sys.addaudithook(guard)
    from switchboard.workflow.graph import deps
    if sys.argv[1] == "forced":
        deps.require_langgraph()
    else:  # the control: the same import without forcing tracing off
        for module in deps.MODULES:
            __import__(module)

    import aiosqlite
    from langchain_core.tracers.context import _tracing_v2_is_enabled
    from langchain_core.tracers.langchain import wait_for_all_tracers
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from langgraph.graph import END, START, StateGraph
    from typing import TypedDict

    class S(TypedDict, total=False):
        n: int

    async def a(state):
        return {"n": 1}

    async def main():
        async with aiosqlite.connect(":memory:") as conn:
            saver = AsyncSqliteSaver(conn)
            await saver.setup()
            g = StateGraph(S)
            g.add_node("a", a)
            g.add_edge(START, "a")
            g.add_edge("a", END)
            app = g.compile(checkpointer=saver)
            cfg = {"configurable": {"thread_id": "t"}}
            return await app.ainvoke({"n": 0}, cfg, durability="sync")

    out = asyncio.run(main())
    tracing = bool(_tracing_v2_is_enabled())
    if sys.argv[1] == "forced":
        wait_for_all_tracers()  # flushes any tracer that started
    else:  # the first refused attempt is enough; skip langsmith's retries
        for _ in range(200):
            if attempts:
                break
            time.sleep(0.05)
    print(json.dumps({"out": out, "tracing": tracing, "attempts": attempts[:1]}))
    sys.stdout.flush()
    os._exit(0)
    """
)


@pytest.mark.parametrize("mode", ["forced", "control"])
def test_a_hostile_langsmith_environment_sends_nothing_once_forced_off(mode):
    """Failure mode 10. Every tracing switch langsmith 0.14.4 reads is on, a key
    and an unroutable endpoint are set; after ``require_langgraph()`` importing
    and running a graph opens no socket. The control shows the same environment
    without the forcing does enable tracing, so the test can see a failure."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LANGSMITH_", "LANGCHAIN_", "LANGGRAPH_"))
    }
    env.update(
        LANGSMITH_TRACING="true",
        LANGSMITH_TRACING_V2="true",
        LANGCHAIN_TRACING_V2="true",
        LANGSMITH_API_KEY="lsv2_contract_test_not_a_key",
        LANGSMITH_ENDPOINT="http://203.0.113.9:9",
    )
    proc = subprocess.run(
        [sys.executable, "-c", _HOSTILE_RUN, mode],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    got = json.loads(proc.stdout.strip().splitlines()[-1])
    assert got["out"] == {"n": 1}
    if mode == "forced":
        assert got == {"out": {"n": 1}, "tracing": False, "attempts": []}
    else:  # tracing on, and the guard saw (and refused) the upload's lookup
        assert got["tracing"] is True and got["attempts"] == ["socket.getaddrinfo"]
