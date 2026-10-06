"""Workflow executors (M5 spec §1). DeliveryEngine owns the guard, answers,
failure questions, recovery, M4R's stall/cap/hook handling and every
performer; an executor only decides when engine.perform is called. Resolved
lazily so a daemon whose LangGraph import fails still runs Python workflows."""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from switchboard.workflow import records

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

EXECUTORS: dict[str, str] = {
    "python": "switchboard.workflow.executors:PythonExecutor",
    "langgraph": "switchboard.workflow.graph.executor:LangGraphExecutor",
}


class ExecutorNotBuilt(RuntimeError):
    """The workflow is pinned to an executor or graph version this daemon lacks."""


class ExecutorUnavailable(RuntimeError):
    """The executor exists but is not usable now (acceptance failed, or its
    graph saves store is closed or failing)."""


# M5 final fix B (product P2-3): one sentence, said once. The dashboard used
# to read "LangGraph unavailable: the langgraph executor is not available:
# graph saves: ...".
_DISPLAY = {"langgraph": "LangGraph", "python": "Python"}


def unavailable_reason(name: str, cause: str) -> str:
    """Why a workflow pinned to executor `name` waits (the engine's waiting
    reason and the API's ``waiting_on``), pointing at the doctor's line."""
    shown = _DISPLAY.get(name, name)
    return (
        f"the {shown} executor is unavailable: {cause}; "
        "see `switchboard doctor` (executor)"
    )


# end M5 final fix B


class WorkflowExecutor(Protocol):
    name: str

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def run(self, engine: DeliveryEngine, wf_id: str) -> None: ...
    def describe(
        self, engine: DeliveryEngine, wf: records.Workflow
    ) -> dict[str, Any]: ...


def load(engine: DeliveryEngine, name: str) -> WorkflowExecutor:
    target = EXECUTORS.get(name)
    if target is None:
        raise ExecutorNotBuilt(f"unknown executor {name!r}")
    module, _, attr = target.partition(":")
    try:
        cls = getattr(importlib.import_module(module), attr)
    except (ImportError, AttributeError) as exc:
        raise ExecutorNotBuilt(
            f"the {name} executor is not available in this daemon: {exc}"
        ) from exc
    return cls(engine)


class PythonExecutor:
    """M4's loop, unchanged: `_advance` under the re-entrant workflow lock."""

    name = "python"

    def __init__(self, engine: DeliveryEngine) -> None:
        self.engine = engine

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def run(self, engine: DeliveryEngine, wf_id: str) -> None:
        async with engine._wf_lock(wf_id):
            await engine._advance(wf_id)

    def describe(self, engine: DeliveryEngine, wf: records.Workflow) -> dict[str, Any]:
        return {"name": "python", "version": None}


@dataclass(frozen=True)
class ExecutorChoice:
    executor: str
    version: str | None
    reason: str


def current_graph(kind: str) -> str | None:
    """The graph version new admissions of `kind` get (graph/spec.py CURRENT,
    Task 7); None when this daemon has none."""
    try:
        from switchboard.workflow.graph import spec as graph_spec  # no LangGraph
    except ImportError:
        return None
    return graph_spec.CURRENT.get(kind)


def choose_for_admission(engine: DeliveryEngine, kind: str) -> ExecutorChoice:
    """Spec §7.2. Python unless the operator chose LangGraph and it passed its
    startup acceptance; never a refusal."""
    if engine.config.settings.delivery.executor == "python":
        return ExecutorChoice("python", None, "setting")
    status = engine.executor_status.get("langgraph")
    if status is None or not status.passed:
        why = status.reason if status is not None else "not started"
        return ExecutorChoice("python", None, f"langgraph unavailable: {why}")
    version = current_graph(kind)
    if version is None:
        return ExecutorChoice("python", None, f"langgraph has no graph for {kind}")
    return ExecutorChoice("langgraph", version, "setting")
