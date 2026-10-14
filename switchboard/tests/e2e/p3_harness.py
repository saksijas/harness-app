"""The P3 end-to-end harness (Phase 3, private evals).

`P3World` is the M4R world (the real daemon in-process, a throwaway state dir
and config, fake runtimes with scripted builders) plus what the eval scenarios
need:

- a fixture repo `fixture` (registered beside `app`) whose history holds the
  start commit `c0` and the solution commit `c1` (adds `mul` and its test);
- `set_dir`: a throwaway eval set (`write_set` / `write_task` build it);
- `solution_files` / `solution_message`: what a scripted builder commits to
  produce `c1`'s change (`agents.build(run, files=..., message=...)`);
- `runtime_starts()`: how many agent sessions the fake runtimes were started
  or resumed for (an eval check must leave it at 0);
- `live_db_snapshot()`: the live state database's mtime and row counts, to
  assert an eval never touched it.

Ways this harness could make a scenario lie, written down before the code:
1. the fixture's `c1` is not a descendant of `c0`, so "a start SHA in the
   repo" would pass for the wrong reason (asserted in the constructor);
2. `write_set` computes `held_out_digest` itself, so a scenario that "tampers"
   re-edits a file after the digest was written, never the digest;
3. `live_db_snapshot` opens the database read-write and so changes what it
   measures (it opens read-only, and reads the mtime first).
"""

import sqlite3
from pathlib import Path
from typing import Any

import yaml

from switchboard.evals import taskset
from tests.e2e.m4_harness import commit_files, git
from tests.e2e.m4r_harness import M4RWorld

C0_FILES = {
    "calc.py": "def add(a, b):\n    return a + b\n",
    "tests/test_calc.py": (
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    ),
}
C1_FILES = {
    "calc.py": (
        "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"
    ),
    "tests/test_calc.py": (
        "from calc import add, mul\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
        "\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
    ),
}
FROZEN = "2026-01-01T00:00:00Z"  # long before any test run


class P3World(M4RWorld):
    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        # the fixture repo: c0 (start), c1 (solution: a function plus its test)
        self.fixture_path = tmp_path / "eval-repos" / "fixture"
        self.fixture_path.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=self.fixture_path)
        self.c0 = commit_files(self.fixture_path, C0_FILES, "c0: add()", self.clock)
        self.c1 = commit_files(self.fixture_path, C1_FILES, "c1: mul()", self.clock)
        assert git("rev-parse", f"{self.c1}~1", cwd=self.fixture_path) == self.c0
        path = self.cfg / "repos.yaml"
        data = yaml.safe_load(path.read_text())
        data["repos"].append({"alias": "fixture", "path": str(self.fixture_path)})
        path.write_text(yaml.safe_dump(data))
        self.solution_files = dict(C1_FILES)
        self.solution_message = "add mul() and its test"
        self.set_dir = tmp_path / "evals"

    # --- the eval set ---------------------------------------------------------

    def write_task(self, task_id: str, **override: Any) -> Path:
        """`tasks/<id>/task.yaml` (a good delivery task unless overridden; a
        value of None drops the key) and a hidden overlay with one test."""
        task: dict[str, Any] = {
            "id": task_id,
            "kind": "delivery",
            "repo": "fixture",
            "start_sha": self.c0,
            "split": "dev",
            "difficulty": "S",
            "source": "fixture history, c1",
            "brief": "Add mul(a, b) to calc.py, with a test.",
            "validation": {"commands": ["python -m pytest -q tests"]},
            "accept": {
                "commands": ["python -m pytest -q accept"],
                "done": "mul(2, 3) == 6",
            },
        }
        task.update(override)
        task = {k: v for k, v in task.items() if v is not None}
        d = self.set_dir / "tasks" / task_id
        (d / "accept").mkdir(parents=True, exist_ok=True)
        (d / "task.yaml").write_text(yaml.safe_dump(task, sort_keys=False))
        (d / "accept" / "test_mul.py").write_text(C1_FILES["tests/test_calc.py"])
        return d

    def write_set(self, frozen: str | None = FROZEN, **override: Any) -> None:
        """`set.yaml` with `held_out_digest` computed from the tasks on disk
        now (so later edits to a held-out task are tampering)."""
        tasks, _ = taskset.load_tasks(self.set_dir)
        data: dict[str, Any] = {
            "name": "fixture-set",
            "version": 1,
            "split_frozen_at": frozen,
            "held_out_digest": taskset.held_out_digest(tasks),
            "gate_paths": ["src/"],
            "defaults": {"budget": {"max_usd": 2.0}},
        }
        data.update(override)
        (self.set_dir / "set.yaml").write_text(yaml.safe_dump(data, sort_keys=False))

    # --- what a scenario asserts on ----------------------------------------------

    def runtime_starts(self) -> int:
        """Agent sessions started or resumed so far, across all runtimes."""
        return len(self.prompt_log)

    def live_db_snapshot(self) -> dict[str, Any]:
        """The live state database's mtime and per-table row counts (empty
        when no daemon has made it yet). Read-only."""
        db = self.state / "sb.db"
        if not db.exists():
            return {}
        mtime = db.stat().st_mtime_ns
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                    " AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            rows = {
                t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
                for t in tables
            }
        finally:
            conn.close()
        return {"mtime_ns": mtime, "rows": rows}
