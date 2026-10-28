"""Read models of the executor and the graph position (M5 spec §10, Task 9).

Everything comes from Core: ``workflows.executor`` / ``executor_version``,
``graph_threads`` (where the thread stands, written by the executor after each
invocation or by Core when the workflow ended, X3) and the ``workflow.admitted``
event (why this executor). The graph saves file is read by one function only,
``graph_out``'s history, and only through ``LangGraphExecutor.history``; a
Python workflow's model never reaches it. Graph state is ids: these models carry
ids, node names and counts, never a save's contents (the pause payload, a
state value, a timestamp of a save).

No LangGraph import here (the API of a daemon that serves only Python imports
this module): the executor object does the lazy imports when it reads history.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from switchboard.core.service import Core
from switchboard.web.models import (
    AcceptanceCheckOut,
    ExecutorOut,
    ExecutorStatusOut,
    GraphNodeOut,
    GraphOut,
    GraphPointOut,
    WaitingOnOut,
)
from switchboard.workflow import executors, records
from switchboard.workflow.graph import spec as gspec

log = logging.getLogger(__name__)
HISTORY_LIMIT = 50
END = gspec.END


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def admitted_reason(core: Core, wf_id: str) -> str | None:
    """Why this executor, from the workflow.admitted event (None: a workflow
    admitted before M5 wrote no reason)."""
    row = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = 'workflow'"
        " AND subject_id = ? AND kind = 'workflow.admitted' ORDER BY id LIMIT 1",
        (wf_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row[0])
    except ValueError:
        return None
    return _str(data.get("executor_reason")) if isinstance(data, dict) else None


def unavailable(engine: Any, wf: records.Workflow) -> str | None:
    """Why the workflow's executor cannot run it now (the text the engine's
    own waiting reason uses), or None. Python is always available."""
    name = wf.executor or "python"
    if name == "python":
        return None
    # M5 final fix B: the engine's sentence (executors.unavailable_reason)
    if engine is None:
        return executors.unavailable_reason(name, "delivery workflows are not running")
    status = engine.executor_status.get(name)
    if status is None:
        return executors.unavailable_reason(name, "not started")
    if not status.passed:
        return executors.unavailable_reason(name, status.reason)
    # end M5 final fix B
    if name == "langgraph" and wf.executor_version not in gspec.GRAPHS:
        return f"graph {wf.executor_version} is not in this daemon"
    return None


def executor_out(
    engine: Any, wf: records.Workflow, *, core: Core | None = None
) -> ExecutorOut:
    """Sync, from Core's rows; `engine` may be None (deliveries off), then
    `core` is needed. A terminal workflow is at ``__end__`` whatever
    ``graph_threads`` says (X3: Core records the end, but a kick that never
    ran must not leave a live node on the page)."""
    core = core if core is not None else engine.core
    reason = admitted_reason(core, wf.id)
    if (wf.executor or "python") == "python":
        return ExecutorOut(name="python", version=None, reason=reason)
    thread = records.graph_thread(core, wf.id)
    pos = thread.position if thread is not None else {}
    pause = pos.get("interrupt")
    pause = pause if isinstance(pause, dict) else {}
    why = unavailable(engine, wf)
    terminal = wf.status in records.TERMINAL
    waiting_on = None
    if not terminal:
        text = why or _str(pause.get("reason"))
        if text:
            waiting_on = WaitingOnOut(
                reason=text,
                step_id=_str(pause.get("step_id")),
                question_id=_str(pause.get("question_id")),
            )
    nxt = pos.get("next")
    return ExecutorOut(
        name="langgraph",
        version=wf.executor_version,
        reason=reason,
        available=why is None,
        thread_id=thread.thread_id if thread else None,
        node=END if terminal else _str(pos.get("node")),
        next=[] if terminal else [str(n) for n in nxt] if isinstance(nxt, list) else [],
        waiting_on=waiting_on,
        invocations=thread.invocations if thread else 0,
        diverged=thread.diverged if thread else 0,
        updated_at=thread.updated_at if thread else None,
    )


def nodes_of(spec: gspec.GraphSpec) -> list[GraphNodeOut]:
    """The phases, then the special nodes, with the declared edges in node
    order. A phase's edges are the recipe's; the await node can be left for
    any other node (an answer can open any step); the acting special nodes
    have none declared (every node may reach the specials and the end)."""
    order = list(spec.nodes)
    out = [
        GraphNodeOut(
            name=name,
            kind="phase",
            edges=[n for n in order if n in spec.edges.get(name, frozenset())],
        )
        for name in spec.phase_nodes
    ]
    for name in gspec.SPECIAL:
        await_node = name == "await_outcome"
        out.append(
            GraphNodeOut(
                name=name,
                kind="await" if await_node else name,  # type: ignore[arg-type]
                edges=[n for n in order if n != name] if await_node else [],
            )
        )
    return out


async def history_of(engine: Any, wf_id: str) -> list[GraphPointOut]:
    """The thread's saves, newest first, at most HISTORY_LIMIT, as positions
    (ids only). A saves file that cannot be read answers no history: the
    position above is Core's and still stands."""
    ex = engine._executors.get("langgraph")
    if ex is None:
        return []
    try:
        points = await ex.history(wf_id, limit=HISTORY_LIMIT)
    except Exception:
        log.warning("workflow %s: graph history unreadable", wf_id, exc_info=True)
        return []
    out = []
    for p in points[:HISTORY_LIMIT]:
        nxt = p.get("next")
        out.append(
            GraphPointOut(
                node=_str(p.get("node")),
                step_id=_str(p.get("step_id")),
                save_id=_str(p.get("save_id")),
                next=[str(n) for n in nxt] if isinstance(nxt, list) else [],
            )
        )
    return out


async def graph_out(engine: Any, wf_id: str) -> GraphOut:
    """NotFound for an unknown workflow. A Python workflow has no graph: its
    recipe's phases are listed for display and the history is empty, with no
    save read."""
    wf = records.get_workflow(engine.core, wf_id)
    position = executor_out(engine, wf)
    if (wf.executor or "python") == "python":
        # 031 Task 14: a retired kind's history (deliver) shows its last graph
        name = gspec.CURRENT.get(wf.kind) or gspec.RETIRED.get(wf.kind, "")
        display = gspec.GRAPHS.get(name)
        nodes = nodes_of(display) if display is not None else []
        return GraphOut(graph="python", nodes=nodes, position=position, history=[])
    spec = gspec.GRAPHS.get(wf.executor_version or "")
    history = []
    if spec is not None and position.available:
        history = await history_of(engine, wf_id)
    return GraphOut(
        graph=wf.executor_version or "langgraph",
        nodes=nodes_of(spec) if spec is not None else [],
        position=position,
        history=history,
    )


def executor_status(engine: Any) -> ExecutorStatusOut:
    """The setting, what new admissions get and why (§7.2), and the last
    acceptance's checks (empty: not started). The saves size is a stat of the
    open store; nothing is opened or created to answer."""
    # 031 Task 14: stack reviews are the kind executors admit (Deliver went)
    choice = executors.choose_for_admission(engine, "review_stack")
    status = engine.executor_status.get("langgraph")
    checks = [
        AcceptanceCheckOut(name=c.name, ok=c.ok, detail=c.detail, fix=c.fix)
        for c in getattr(status, "checks", ())
    ]
    store = getattr(engine._executors.get("langgraph"), "store", None)
    size = None
    if store is not None:
        try:
            size = store.size()
        except OSError:
            size = None
    return ExecutorStatusOut(
        setting=engine.config.settings.delivery.executor,
        new_admissions=choice.executor,  # type: ignore[arg-type]
        reason=choice.reason,
        acceptance=checks,
        saves_bytes=size,
    )
