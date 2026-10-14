"""The P2c end-to-end harness (Phase 2c, agents request helper agents).

`HelperWorld` is the M4R world (the real daemon in-process, a throwaway state
dir and config) plus what the helper scenarios need:

- `request(run_id, kind, brief)`: a worker's `request_agent` call through
  Core's handler (wired in Task 2; until then NotImplementedError);
- `helpers()`: the `helper_requests` rows, in creation order;
- `script_helper(kind, final_text)`: the scripted runtime answer for the next
  child run of that kind (consumed from Task 3 on);
- `new_parent(title)`: a task row to hang requests on.

Ways this harness could make a scenario lie, written down before the code:
1. `helpers()` reads a different table than the one Core writes;
2. a scripted answer for one kind is served to another kind;
3. `request` swallows the handler's refusal and returns success text.
"""

from pathlib import Path
from typing import Any

from tests.e2e.m4r_harness import M4RWorld


class HelperWorld(M4RWorld):
    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        self.helper_scripts: list[tuple[str, str]] = []

    def new_parent(self, title: str = "parent") -> str:
        """A plain task row (the parent of helper requests); its id."""
        return self.call(lambda: self.core.create_task(title, "app", body="x")).id

    def request(self, run_id: str, kind: str, brief: str) -> str:
        """A worker's `request_agent {kind, brief}` through Core's handler;
        the text the worker is told. Wired in Task 2."""
        raise NotImplementedError("request needs Task 2's Core handler")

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
