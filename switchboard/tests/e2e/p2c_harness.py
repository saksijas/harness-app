"""The P2c end-to-end harness (Phase 2c, agents request helper agents).

`HelperWorld` is the M4R world (the real daemon in-process, a throwaway state
dir and config) plus what the helper scenarios need:

- `request(run_id, kind, brief)`: a worker's `request_agent` call through
  Core's handler (the runtime callback), its answer; `request_task` the
  same call left open (an asyncio.Task); `hold_helpers()` keeps every new
  request at work (`running`, the stand-in for a started helper) until
  `resolve(id, text)`; `skip_dispatch()` leaves it undispatched;
- `helpers()`: the `helper_requests` rows, in creation order;
- `script_helper(kind, final_text)`: the scripted runtime answer for the next
  child run of that kind (consumed from Task 3 on);
- `new_parent(title)`: a task row to hang requests on.

Ways this harness could make a scenario lie, written down before the code:
1. `helpers()` reads a different table than the one Core writes;
2. a scripted answer for one kind is served to another kind;
3. `request` swallows the handler's refusal and returns success text.
"""

import asyncio
from pathlib import Path
from typing import Any

from tests.e2e.legacy_wakes import LEGACY_WAKES  # 057
from tests.e2e.m4r_harness import M4RWorld


class HelperWorld(M4RWorld):
    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        self.helper_scripts: list[tuple[str, str]] = []
        # 031 Task 14: an `implement` proposal is a composed draft
        self.edit_settings(compose={"enabled": True, **LEGACY_WAKES})

    def new_parent(self, title: str = "parent") -> str:
        """A plain task row (the parent of helper requests); its id."""
        return self.call(lambda: self.core.create_task(title, "app", body="x")).id

    # P2c Task 2
    def request_task(self, run_id: str, kind: str, brief: str) -> asyncio.Task:
        """The run's runtime calls `request_agent` through the same callback
        both runtimes use (`RunManager.request_agent`); the open call."""
        rt = self.runtimes[self.call(self.core.get_run, run_id).runtime]
        return self.call(
            lambda: asyncio.create_task(rt.callbacks.request_agent(run_id, kind, brief))
        )

    def request(self, run_id: str, kind: str, brief: str) -> str:
        """A worker's `request_agent {kind, brief}` through Core's handler;
        the text the worker is told."""
        task = self.request_task(run_id, kind, brief)
        self.wait(lambda: self.call(task.done), "the request_agent answer")
        return self.call(task.result)

    def hold_helpers(self) -> None:
        """New requests are dispatched and stay at work: Core's dispatch only
        moves the row to `running` (the stand-in for Task 3's started
        helper; this daemon only, a restart builds a new manager)."""
        from switchboard.helpers import store as helper_store

        async def held(helper_id: str) -> None:
            with self.core.tx() as conn:
                helper_store.set_state_tx(conn, helper_id, "running", now=self.clock())

        self.manager._dispatch_helper = held  # type: ignore[method-assign]

    def skip_dispatch(self) -> None:
        """New requests are never dispatched: the daemon dies between
        `request_helper` and the dispatch (the row stays `requested`)."""

        async def never(helper_id: str) -> None:
            return None

        self.manager._dispatch_helper = never  # type: ignore[method-assign]

    def resolve(self, helper_id: str, text: str) -> bool:
        return self.call(self.manager.resolve_helper, helper_id, text)

    # end P2c Task 2

    def helpers(self) -> list[dict]:
        rows = self.call(
            lambda: self.core.conn.execute(
                "SELECT * FROM helper_requests ORDER BY created_at, rowid"
            ).fetchall()
        )
        return [dict(r) for r in rows]

    def script_helper(self, kind: str, final_text: str) -> None:
        """The runtime's final answer for the next child run of `kind`."""
        self.helper_scripts.append((kind, final_text))

    # P2c Task 3
    def _runtimes(self, config: Any) -> dict[str, Any]:
        """Each FakeRuntime start of a helper child consumes the first
        `script_helper` answer of its kind: the child says it and ends its
        turn, in its own task (a real runtime never ends a turn inside
        `start`). A child with no script stays at work."""
        from switchboard.runtimes.fake import FakeRuntime

        rts = super()._runtimes(config)
        for rt in rts.values():
            if isinstance(rt, FakeRuntime):
                self._script_children(rt)
        return rts

    def _script_children(self, rt: Any) -> None:
        real = rt.start

        async def start(spec: Any, prompt: str) -> None:
            await real(spec, prompt)
            row = self.core.conn.execute(
                "SELECT h.kind FROM helper_requests h JOIN runs r"
                " ON r.task_id = h.child_task_id WHERE r.id = ?",
                (spec.run_id,),
            ).fetchone()
            if row is None:
                return
            at = next(
                (i for i, (k, _) in enumerate(self.helper_scripts) if k == row[0]),
                None,
            )
            if at is None:
                return
            _, text = self.helper_scripts.pop(at)

            async def finish() -> None:
                await rt.say(spec.run_id, text)
                await rt.callbacks.turn_finished(spec.run_id, text)

            if getattr(self, "finish_inside_start", False):
                await finish()  # Fix round 1: the turn ends inside `start`
                return
            task = asyncio.get_running_loop().create_task(finish())
            self.__dict__.setdefault("finishing", set()).add(task)

        rt.start = start

    # end P2c Task 3
