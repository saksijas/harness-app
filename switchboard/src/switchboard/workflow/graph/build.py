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


# M5 wave review fix
# S1: every node and the router take the workflow id from
# config["configurable"]["workflow_id"], which the executor sets from the
# thread it invokes; graph state's `workflow_id` is a label only, so a save
# naming another workflow never decides whom a node acts for. LangGraph
# injects the run's config into a parameter named `config` left unannotated
# (typing it RunnableConfig would need a langchain import here).
# Pinning (spec §7.4): a workflow Core moved to Python mid-invocation (the
# operator's repair) is never acted on: the acting node does nothing,
# await_outcome never pauses and the router ends the thread.
def _workflow_of(config: Any) -> str:
    """The invoked thread's workflow, as the executor set it (KeyError
    without it: a bug, never a fallback to graph state)."""
    return config["configurable"]["workflow_id"]


def _repaired(view: records.WorkflowView) -> bool:
    """Core moved the workflow off LangGraph (spec §7.4's one-way repair)."""
    return view.workflow.executor != "langgraph"


# end M5 wave review fix


def _acting_node(
    spec: GraphSpec,
    engine: Any,
    progress_of: Callable[[str], st.Progress],
    name: str,
):
    # M5 wave review fix: the id from the config (S1); a repaired workflow
    # is not acted on (the router then ends the thread).
    async def node(state: st.GraphState, config) -> dict:
        wf_id = _workflow_of(config)
        # end M5 wave review fix
        progress = progress_of(wf_id)
        async with engine.workflow_lock(wf_id):  # X1: this task owns the lock
            try:
                view = records.load_view(engine.core, wf_id)
                # M5 wave review fix
                if _repaired(view):
                    return {"last_node": name}
                # end M5 wave review fix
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

    # M5 wave review fix
    async def await_outcome(state: st.GraphState, config) -> dict:
        wf_id = _workflow_of(config)
        progress = progress_of(wf_id)
        view = records.load_view(engine.core, wf_id)
        if _repaired(view):
            return {"last_node": "await_outcome"}  # no pause: the router ends
        # end M5 wave review fix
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
    # M5 wave review fix
    async def route(state: st.GraphState, config) -> str:
        wf_id = _workflow_of(config)
        # end M5 wave review fix
        # M5 final fix B (security M5): last_node comes from a save; anything
        # but a str (a forged list or dict would make spec.allowed raise, and
        # advance ask a failure question) routes as START: Core decides, at
        # most a replay, never an alarm with a non-str source.
        last = state.get("last_node")
        last = last if isinstance(last, str) else START
        # end M5 final fix B
        progress = progress_of(wf_id)
        if progress.hold is not None and last != "await_outcome":
            return "await_outcome"  # X2
        view = records.load_view(engine.core, wf_id)
        # M5 wave review fix
        if _repaired(view):
            return END
        # end M5 wave review fix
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
