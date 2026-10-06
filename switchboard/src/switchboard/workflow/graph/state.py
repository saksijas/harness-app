"""The graph state and the executor's per-invocation memory (M5 spec §2.3-§2.4,
revision X2-X4). Graph state holds ids only and is never read to decide an
action: nodes and the router read Core. No LangGraph import here."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, TypedDict

from switchboard.core.service import Core
from switchboard.workflow import records
from switchboard.workflow.engine import (
    Finish,
    RaiseFailure,
    RaiseGate,
    ReadOutput,
    RunCoreStep,
    StartAgentStep,
    StepRunEnded,
    TaskClosed,
    Wait,
)
from switchboard.workflow.graph.spec import END, START, GraphSpec
from switchboard.workflow.records import WorkflowView

# Actions that name a step: they run in the node of that step's kind.
STEP_ACTIONS = (StartAgentStep, ReadOutput, RaiseGate, StepRunEnded, RunCoreStep)


class GraphState(TypedDict, total=False):
    # M5 wave review fix: a label only (S1). Nodes and the router read the
    # workflow from config["configurable"]["workflow_id"]; the executor
    # starts a new generation when a save's label names another workflow.
    # end M5 wave review fix
    workflow_id: str  # the thread's workflow (thread id = wf id, §3.3)
    task_id: str
    kind: str  # "deliver" | "review_stack"
    recipe_version: int  # workflows.version (M4: 1)
    graph: str  # "deliver/1" | "review_stack/1" (workflows.executor_version)
    step_id: str | None  # the step the last node acted on (or the open one)
    step_kind: str | None
    run_id: str | None
    candidate_id: str | None
    outputs: dict[str, str]  # latest accepted output id per kind (+ approved_plan)
    question_id: str | None  # the pending workflow question while waiting
    last_node: str  # for the divergence check (§2.6)
    last_action: str | None  # "StartAgentStep:st_…" (display only)


@dataclass
class Progress:
    """X2: what one invocation remembers, never saved. `hold`: (reason, mark
    hash) once an action changed nothing (the invocation parks until the
    fingerprint moves); `conflicted`: the fingerprint of the first Conflict
    (a second one on the same rows is a bug, asked)."""

    hold: tuple[str, str] | None = None
    conflicted: tuple | None = None


def _primitive(value: Any) -> bool:
    if value is None or isinstance(value, str | int | float | bool):
        return True
    if isinstance(value, list):
        return all(_primitive(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _primitive(v) for k, v in value.items())
    return False


def check_primitive(update: dict) -> dict:
    """The update itself when every value is a JSON primitive (str, int, float,
    bool, None, or lists and str-keyed dicts of those); TypeError otherwise (a
    bug: the strict serializer would refuse the save)."""
    for key, value in update.items():
        if not isinstance(key, str) or not _primitive(value):
            raise TypeError(f"graph state {key!r} is not a JSON primitive: {value!r}")
    return update


def _step(view: WorkflowView, step_id: str | None) -> records.Step | None:
    return next((s for s in view.steps if s.id == step_id), None)


def initial_state(view: WorkflowView, spec: GraphSpec) -> GraphState:
    wf, s = view.workflow, view.open_step
    outputs = {"approved_plan": wf.approved_plan_id} if wf.approved_plan_id else {}
    return GraphState(
        workflow_id=wf.id,
        task_id=view.task.id,
        kind=wf.kind,
        recipe_version=wf.version,
        graph=spec.name,
        step_id=s.id if s else None,
        step_kind=s.kind if s else None,
        run_id=view.run.id if view.run else None,
        candidate_id=view.candidate.id if view.candidate else None,
        outputs=outputs,
        question_id=view.question.id if view.question else None,
        last_node=START,
        last_action=None,
    )


def _arg(action: Any) -> str | None:
    for name in ("step_id", "status", "reason"):
        if (value := getattr(action, name, None)) is not None:
            return str(value)
    return None


def refs(core: Core, view: WorkflowView, *, last_node: str, action: Any) -> dict:
    """The ids an acting node writes after its action (`view`: Core after it)."""
    step_id = getattr(action, "step_id", None) or (
        view.open_step.id if view.open_step else None
    )
    step = _step(view, step_id)
    arg = _arg(action)
    name = type(action).__name__
    return {
        "step_id": step_id,
        "step_kind": step.kind if step else None,
        "run_id": view.run.id if view.run else None,
        "candidate_id": view.candidate.id if view.candidate else None,
        "outputs": records.accepted_output_ids(core, view.workflow.id),
        "question_id": view.question.id if view.question else None,
        "last_node": last_node,
        "last_action": f"{name}:{arg}" if arg is not None else name,
    }


def node_for(spec: GraphSpec, view: WorkflowView, action: Any) -> str:
    """The node that carries out `action`. A Wait is END for a terminal
    workflow (X3), else await_outcome; TaskClosed is `close` (X4); a step
    action runs in its step kind's phase node (ValueError: a bug)."""
    if isinstance(action, Wait):
        return END if view.workflow.status in records.TERMINAL else "await_outcome"
    if isinstance(action, Finish):
        return "finish"
    if isinstance(action, RaiseFailure):
        return "failure"
    if isinstance(action, TaskClosed):
        return "close"
    if isinstance(action, STEP_ACTIONS):
        step = _step(view, action.step_id)
        if step is None:
            raise ValueError(
                f"{action!r} names a step not in workflow {view.workflow.id}"
            )
        if step.kind not in spec.phase_nodes:
            raise ValueError(
                f"graph {spec.name} has no node for step kind {step.kind!r}"
            )
        return step.kind
    raise ValueError(f"no graph node carries out {action!r}")


def wait_key(view: WorkflowView, action: Wait) -> list:
    """What identifies a wait: a kick resumes the thread only when it changed."""
    s, r, q = view.open_step, view.run, view.question
    return [
        action.reason,
        view.workflow.status,
        s.id if s else None,
        s.state if s else None,
        r.id if r else None,
        r.status if r else None,
        q.id if q else None,
    ]


def _ids(view: WorkflowView) -> dict:
    return {
        "step_id": view.open_step.id if view.open_step else None,
        "run_id": view.run.id if view.run else None,
        "question_id": view.question.id if view.question else None,
    }


def wait_payload(view: WorkflowView, action: Wait) -> dict:
    return {"key": wait_key(view, action), "reason": action.reason, **_ids(view)}


def mark_hash(mark: tuple) -> str:
    return hashlib.sha256(repr(mark).encode()).hexdigest()[:16]


def hold_payload(view: WorkflowView, reason: str, mark: str) -> dict:
    """X2: parked until the fingerprint (`mark`, a hash) changes."""
    return {"key": ["hold", mark], "reason": reason, **_ids(view)}


def current_key(engine: Any, view: WorkflowView, action: Any) -> list:
    """The key Core gives now, compared with the pending interrupt's key."""
    if isinstance(action, Wait):
        return wait_key(view, action)
    return ["hold", mark_hash(engine.fingerprint(view))]


def position_from(snapshot: Any) -> dict:
    """Where a thread stands (graph_threads.position), from `aget_state`."""
    nxt = [str(n) for n in snapshot.next]
    pending = [i.value for i in (snapshot.interrupts or ())]
    config = (snapshot.config or {}).get("configurable", {})
    values = snapshot.values or {}
    return check_primitive(
        {
            "node": nxt[0] if nxt else END,
            "next": nxt,
            "interrupt": pending[0] if pending else None,
            "save_id": config.get("checkpoint_id"),
            "step_id": values.get("step_id"),
            "at": snapshot.created_at,
        }
    )
