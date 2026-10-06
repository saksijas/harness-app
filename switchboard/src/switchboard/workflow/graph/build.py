"""The compiled graphs (M5 spec §2, revision X1-X4). Every node and the router
are async and run on the event loop, each in its own child task; every
decision is read from Core. Acting nodes take the workflow lock themselves.

- X1: an acting node takes ``engine.workflow_lock(wf)`` around its
  read-decide-perform; the invoking task (the executor) never holds it, so a
  close inside an action re-enters it from the node's own task.
- X2: "no progress" and the double-``Conflict`` guard are written to the
  executor's per-invocation ``Progress`` (``progress_of(wf)``), never to graph
  state; a hold parks the invocation at ``await_outcome``.
- X3: the router routes a terminal workflow's ``Wait`` to ``END``.
- X4: ``TaskClosed`` runs in the ``close`` node.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from switchboard.core.service import NotFound
from switchboard.workflow import kinds, records, transitions
from switchboard.workflow.graph import deps
from switchboard.workflow.graph import state as st
from switchboard.workflow.graph.spec import END, START, GraphSpec

log = logging.getLogger(__name__)
ACTING = ("failure", "finish", "close")


def _acting_node(
    spec: GraphSpec,
    engine: Any,
    progress_of: Callable[[str], st.Progress],
    name: str,
):
    async def node(state: st.GraphState) -> dict:
        wf_id = state["workflow_id"]
        progress = progress_of(wf_id)
        async with engine.workflow_lock(wf_id):  # X1: this task owns the lock
            try:
                view = records.load_view(engine.core, wf_id)
                action = engine.decide_for(view)
            except (kinds.KindNotBuilt, NotFound) as exc:
                progress.hold = (str(exc), "not-decidable")
                return {"last_node": name}
            if st.node_for(spec, view, action) != name:
                return {"last_node": name}  # Core moved on: route again, do nothing
            mark = engine.fingerprint(view)
            engine._waiting.pop(wf_id, None)
            try:
                await engine.perform(view, action)
            except transitions.Conflict as exc:  # X2: M4's double-Conflict rule
                if progress.conflicted != mark:
                    progress.conflicted = mark
                    return {"last_node": name}  # a lost race: decide again
                log.error("workflow %s: %s, and nothing moved", wf_id, exc)
                await engine.fail_unexpected(wf_id, action, exc)
                # then as any action: a question that changed nothing parks
            except Exception as exc:  # never escape into LangGraph (spec §5.2)
                log.exception("workflow %s: node %s failed", wf_id, name)
                await engine.fail_unexpected(wf_id, action, exc)
            after = records.load_view(engine.core, wf_id)
            if engine.fingerprint(after) == mark:  # X2: the action changed nothing
                reason = engine._waiting.setdefault(wf_id, "in progress")
                progress.hold = (reason, st.mark_hash(mark))
            return st.check_primitive(
                st.refs(engine.core, after, last_node=name, action=action)
            )

    node.__name__ = f"node_{name}"
    return node


def _await_node(
    spec: GraphSpec, engine: Any, progress_of: Callable[[str], st.Progress]
):
    from langgraph.types import interrupt

    from switchboard.workflow.engine import Wait

    async def await_outcome(state: st.GraphState) -> dict:
        wf_id = state["workflow_id"]
        progress = progress_of(wf_id)
        view = records.load_view(engine.core, wf_id)
        try:
            action = engine.decide_for(view)
        except kinds.KindNotBuilt as exc:
            action, progress.hold = None, progress.hold or (str(exc), "not-decidable")
        # No side effect before interrupt(): this node re-runs from its start on
        # resume (contract test 1) and only re-reads Core.
        if isinstance(action, Wait):
            if view.workflow.status in records.TERMINAL:
                return {"last_node": "await_outcome"}  # X3: the router ends it
            if action.reason == "no open step":
                log.error("workflow %s has no open step and no outcome", wf_id)
            interrupt(st.wait_payload(view, action))
        elif progress.hold is not None:  # X2: parked until the fingerprint moves
            interrupt(st.hold_payload(view, *progress.hold))
        return {"last_node": "await_outcome"}

    return await_outcome


def _router(spec: GraphSpec, engine: Any, progress_of: Callable[[str], st.Progress]):
    async def route(state: st.GraphState) -> str:
        wf_id = state["workflow_id"]
        last = state.get("last_node", START)
        progress = progress_of(wf_id)
        if progress.hold is not None and last != "await_outcome":
            return "await_outcome"  # X2
        view = records.load_view(engine.core, wf_id)
        try:
            action = engine.decide_for(view)
        except kinds.KindNotBuilt as exc:
            progress.hold = (str(exc), "not-decidable")
            return "await_outcome"
        target = st.node_for(spec, view, action)  # X3: a terminal Wait is END
        if target != END and not spec.allowed(last, target):
            step = getattr(action, "step_id", None)
            log.error(
                "workflow %s: graph %s diverged %s -> %s",
                wf_id,
                spec.name,
                last,
                target,
            )
            transitions.mark_diverged(
                engine.core,
                wf_id,
                src=last,
                dst=target,
                step_id=step,
                action=type(action).__name__,
            )
        return target  # Core decides; the declared edges only raise the alarm

    return route


def compile_graph(
    spec: GraphSpec,
    engine: Any,
    saver: Any,
    progress_of: Callable[[str], st.Progress],
) -> Any:
    """The compiled graph for `spec`, saving through `saver` (None: no saves).
    `engine` provides core, decide_for, perform, fail_unexpected, fingerprint,
    workflow_lock and _waiting; `progress_of(wf)` the invocation's Progress."""
    deps.require_langgraph()
    from langgraph.graph import StateGraph

    g = StateGraph(st.GraphState)
    for name in (*spec.phase_nodes, *ACTING):
        g.add_node(name, _acting_node(spec, engine, progress_of, name))
    g.add_node("await_outcome", _await_node(spec, engine, progress_of))
    targets = [*spec.nodes, END]
    route = _router(spec, engine, progress_of)
    g.add_conditional_edges(START, route, targets)
    for name in spec.nodes:
        g.add_conditional_edges(name, route, targets)
    return g.compile(checkpointer=saver)
