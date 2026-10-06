"""LangGraphExecutor (M5 spec §5.2, revision X1-X3). Called by
DeliveryEngine.advance WITHOUT the workflow lock: it holds its own invocation
lock per thread, and the graph's acting nodes take the workflow lock. Resumes
a parked thread only when Core's wait key changed; replays a pending node
after a crash; starts from START otherwise.

As built (the Task 1, 5 and 7 notes):
- a resume is sent only to a thread with a pending interrupt (Task 1 FM3b: a
  resume on a thread with no save runs the graph from START);
- ``await_outcome`` has no side effect, so the waiting reason is set here from
  each pause's reason, as M4's ``_advance`` sets it from each Wait;
- a parked X2 hold is retried by every new kick: the no-progress guard lives
  in one invocation's ``Progress`` (X2), never in a save, exactly as each M4
  ``advance`` starts with no "before" mark. A wait for a busy workspace ends
  with a reservation, which the fingerprint does not hold, so comparing the
  hold's key would park it for good. A kick on a hold costs one node
  execution and at most two saves;
- ``NotFound`` from ``await_outcome`` or the router is M4's logged "does not
  exist", never a failure question.

M5 wave review fix:
- S1: the invocation's config carries ``workflow_id`` (the nodes and the
  router read it there, never from state); a save whose ``workflow_id`` label
  names another workflow is superseded by a new generation, as an unreadable
  save is (E6);
- a "workspace busy" hold is resumed only once the task's reservation is
  free, read without writing (as M4's ``_still_waiting`` reads capacity);
  until then a kick re-arms M4's busy timer and writes nothing, so the busy
  timer no longer adds two saves every 5 seconds;
- a workflow Core moved to Python (the operator's repair) is never invoked:
  ``_invoke`` returns at once and hands it to Python with a kick, as it does
  when the repair lands during an invocation (the graph ends without acting).
end M5 wave review fix
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Any

from switchboard.core.runs import WorkspaceBusy  # M5 wave review fix
from switchboard.core.service import NotFound
from switchboard.workflow import kinds, records, transitions
from switchboard.workflow.executors import ExecutorNotBuilt, ExecutorUnavailable
from switchboard.workflow.graph import spec as gspec
from switchboard.workflow.graph import state as st

log = logging.getLogger(__name__)
RECURSION_LIMIT = 50  # 2 x M4's MAX_STEPS_PER_ADVANCE
STORE_ERRORS = (sqlite3.Error, OSError)


class LangGraphExecutor:
    name = "langgraph"

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.store: Any = None  # set by start_executors after acceptance passes
        self._compiled: dict[str, Any] = {}
        self._invoking: dict[str, asyncio.Lock] = {}  # one invocation per thread (X1)
        self._users: dict[str, int] = {}  # tasks holding or waiting for each lock
        self._progress: dict[str, st.Progress] = {}  # per invocation (X2)

    async def start(self) -> None:  # the store is opened by acceptance (Task 5)
        return None

    async def stop(self) -> None:
        store, self.store = self.store, None
        self._compiled.clear()
        if store is not None:
            await store.close()

    def progress(self, wf_id: str) -> st.Progress:
        return self._progress.setdefault(wf_id, st.Progress())

    def _graph(self, name: str | None) -> tuple[gspec.GraphSpec, Any]:
        spec = gspec.GRAPHS.get(name or "")
        if spec is None:
            raise ExecutorNotBuilt(f"graph {name} is not in this daemon")
        if self.store is None:
            raise ExecutorUnavailable("the graph saves store is not open")
        if spec.name not in self._compiled:
            from switchboard.workflow.graph.build import compile_graph

            self._compiled[spec.name] = compile_graph(
                spec, self.engine, self.store.saver, self.progress
            )
        return spec, self._compiled[spec.name]

    async def run(self, engine: Any, wf_id: str) -> None:
        """One invocation of the workflow's thread at a time: a kick spawned
        inside a node (fail_step -> run_stopped) waits here, never on the
        workflow lock, which the node's own task holds (X1)."""
        lock = self._invoking.setdefault(wf_id, asyncio.Lock())
        self._users[wf_id] = self._users.get(wf_id, 0) + 1
        try:
            async with lock:
                await self._run(engine, wf_id)
        finally:
            left = self._users.get(wf_id, 1) - 1
            if left > 0:
                self._users[wf_id] = left
            else:  # nobody holds or waits for it: a later run makes a new one
                self._users.pop(wf_id, None)
                self._invoking.pop(wf_id, None)

    async def _store_alive(self) -> bool:
        store = self.store
        if store is None:
            return False
        try:
            async with store.conn.execute("SELECT 1") as cur:
                await cur.fetchone()
        except Exception:
            return False
        return True

    async def _state(
        self, graph: Any, wf_id: str, cfg: dict, *, reset: bool = True
    ) -> Any:
        try:
            return await graph.aget_state(cfg)
        except STORE_ERRORS as exc:  # the store itself (E29)
            raise ExecutorUnavailable(f"graph saves unavailable: {exc}") from exc
        except Exception as exc:
            if not await self._store_alive():  # a closed store is no bad save
                raise ExecutorUnavailable(f"graph saves unavailable: {exc}") from exc
            if not reset:
                raise
            # An unreadable save (a refused tag, a corrupt row): E6. Its rows
            # stay; the thread restarts from Core under a new generation.
            log.exception(
                "workflow %s: save of %s unreadable",
                wf_id,
                cfg["configurable"]["thread_id"],
            )
            thread = transitions.reset_graph_thread(
                self.engine.core, wf_id, error=repr(exc)
            )
            cfg["configurable"]["thread_id"] = thread.thread_id
            return await self._state(graph, wf_id, cfg, reset=False)

    async def _run(self, engine: Any, wf_id: str) -> None:
        try:
            await self._invoke(engine, wf_id)
        except NotFound as exc:  # M4: logged, never asked
            log.error("workflow %s: not found: %s", wf_id, exc)

    async def _invoke(self, engine: Any, wf_id: str) -> None:
        from langgraph.errors import GraphRecursionError
        from langgraph.types import Command

        from switchboard.workflow.engine import Wait

        core = engine.core
        wf = records.get_workflow(core, wf_id)
        if wf.status in records.TERMINAL:  # ended while this kick waited (X3)
            transitions.end_graph_thread(core, wf_id, reason=wf.status)
            engine._waiting[wf_id] = wf.status
            return
        # M5 wave review fix: repaired to Python while this kick waited (or
        # before it reached here): never invoked; Python's path takes it.
        if wf.executor != self.name:
            engine.kick(wf_id)
            return
        # end M5 wave review fix
        spec, graph = self._graph(wf.executor_version)
        thread = records.graph_thread(core, wf_id)
        if thread is None:
            thread = transitions.ensure_graph_thread(core, wf_id, graph=spec.name)
        # M5 wave review fix: the nodes and the router read the workflow here
        cfg: dict[str, Any] = {
            "configurable": {"thread_id": thread.thread_id, "workflow_id": wf_id},
            "recursion_limit": RECURSION_LIMIT,
        }
        # end M5 wave review fix
        snap = await self._state(graph, wf_id, cfg)
        # M5 wave review fix: a save labelled with another workflow (S1)
        label = (snap.values or {}).get("workflow_id")
        if label is not None and label != wf_id:
            log.error(
                "workflow %s: save of %s names workflow %r",
                wf_id,
                cfg["configurable"]["thread_id"],
                label,
            )
            thread = transitions.reset_graph_thread(
                core, wf_id, error=f"the save names workflow {label!r}"
            )
            cfg["configurable"]["thread_id"] = thread.thread_id
            snap = await self._state(graph, wf_id, cfg, reset=False)
        # end M5 wave review fix
        view = records.load_view(core, wf_id)
        action = engine.decide_for(view)  # KindNotBuilt: advance waits with it
        key = st.current_key(engine, view, action)
        graph_input: Any
        if snap.interrupts:  # parked at await_outcome
            parked = snap.interrupts[0].value
            same = isinstance(parked, dict) and parked.get("key") == key
            if same and isinstance(action, Wait):  # nothing Core recorded changed
                engine._waiting[wf_id] = action.reason
                return  # no resume, no save
            # M5 wave review fix
            if same and self._still_busy(engine, wf_id, view, parked):
                return  # no resume, no save: the busy timer kicks again
            # end M5 wave review fix
            graph_input = Command(resume={"cause": "kick"})
        elif snap.next:  # a node was pending at a crash: replay it
            graph_input = None
        else:  # a new thread (or generation), or one Core reopened
            graph_input = st.initial_state(view, spec)
        self._progress[wf_id] = st.Progress()
        try:
            await graph.ainvoke(graph_input, cfg, durability="sync")
        except GraphRecursionError:
            log.error(
                "workflow %s did not settle within %d graph steps",
                wf_id,
                RECURSION_LIMIT,
            )
        except STORE_ERRORS as exc:  # a save failed: Core may be ahead (a replay)
            raise ExecutorUnavailable(f"graph saves unavailable: {exc}") from exc
        except NotFound:
            raise
        except Exception as exc:
            if not await self._store_alive():
                raise ExecutorUnavailable(f"graph saves unavailable: {exc}") from exc
            raise  # a bug: advance asks (E29)
        finally:
            self._progress.pop(wf_id, None)
        after = await self._state(graph, wf_id, cfg, reset=False)
        transitions.record_graph_position(core, wf_id, st.position_from(after))
        self._settle_reason(engine, wf_id, after)
        # M5 wave review fix: the repair landed during this invocation (the
        # graph ended without acting): Python's path takes the workflow on.
        if records.get_workflow(core, wf_id).executor != self.name:
            engine.kick(wf_id)
        # end M5 wave review fix

    # M5 wave review fix
    def _still_busy(
        self, engine: Any, wf_id: str, view: records.WorkflowView, parked: dict
    ) -> bool:
        """A "workspace busy" hold whose workspace is still reserved, read
        without writing (M4's `_still_waiting` reads capacity the same way):
        M4's busy timer is re-armed (with the holder's reason) and nothing is
        resumed or saved. False for any other hold, or once it is free."""
        reason = parked.get("reason")
        if not (isinstance(reason, str) and reason.startswith("workspace busy")):
            return False
        held = engine.core.held_reservation(view.task.id)
        if held is None:
            return False
        engine._busy_wait(wf_id, WorkspaceBusy(view.task.id, held.run_id))
        return True

    # end M5 wave review fix

    def _settle_reason(self, engine: Any, wf_id: str, after: Any) -> None:
        """The waiting reason the invocation ends with, as M4's `_advance`
        leaves it: a pause's own reason (a Wait's, or a hold's busy or "in
        progress"), else the final Wait's, else none."""
        from switchboard.workflow.engine import Wait

        if after.interrupts:
            pause = after.interrupts[0].value
            if isinstance(pause, dict) and pause.get("reason"):
                engine._waiting[wf_id] = pause["reason"]
                return
        try:
            final = engine.decide_for(records.load_view(engine.core, wf_id))
        except kinds.KindNotBuilt as exc:
            engine._waiting[wf_id] = str(exc)
            return
        if isinstance(final, Wait):
            engine._waiting[wf_id] = final.reason
        else:
            engine._waiting.pop(wf_id, None)

    async def history(self, wf_id: str, limit: int = 50) -> list[dict]:
        """The thread's saves, newest first, as positions (ids only)."""
        thread = records.graph_thread(self.engine.core, wf_id)
        if thread is None or self.store is None:
            return []
        _, graph = self._graph(thread.graph)
        cfg = {"configurable": {"thread_id": thread.thread_id}}
        saves = graph.aget_state_history(cfg, limit=limit)
        return [st.position_from(s) async for s in saves]

    def describe(self, engine: Any, wf: records.Workflow) -> dict:
        return {
            "name": "langgraph",
            "version": wf.executor_version,
            "thread": records.graph_thread(engine.core, wf.id),
        }
