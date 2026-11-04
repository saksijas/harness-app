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

    # 031 Task 12: what an `eval run --workflow b` attempt's instance did
    @property
    def eval_instances(self) -> list[Any]:
        """The eval instances a scenario's poll hook saw, in order."""
        return self.__dict__.setdefault("_eval_instances", [])

    def watch_instance(self, instance: Any) -> None:
        if not any(i is instance for i in self.eval_instances):
            self.eval_instances.append(instance)

    def captured_pushes(self) -> list[dict]:
        """Every push the instances' compose captures recorded, oldest
        first (capture.json's `pushes`, per instance in order)."""
        return [p for inst in self.eval_instances for p in captured_pushes(inst)]

    def github_calls(self) -> list[str]:
        """Every gh call the instances made but the login check: the
        engine's runner (`LoginOnlyGh.calls`) and the refusing `gh_cli`'s
        log."""
        return [c for inst in self.eval_instances for c in github_calls(inst)]

    # end 031 Task 12


# P3 Task 3
class EvalDriver:
    """An `EvalInstance` (the headless eval daemon) on the fixture repo at
    `start_sha`, entered on its own event loop (a blocking portal), with the
    world's fakes at the boundaries (FakeRuntime, DirectCheckRunner, the
    world's monotonic clock and process probe). It has the surface M4's
    `Agents` drives (`call`, `core`, `manager`, `settle`, `clock`), so the
    scripted agents work in the eval instance unchanged.

    Ways this driver could make a scenario lie, written down before the
    code:
    1. the eval daemon's tick runs on wall time and does work the scenario
       did not ask for: a fresh `TickGate` is installed and never released;
    2. the live config the instance is built from is not the world's: it
       is `load_config(world.cfg)`, the file the live daemon reads;
    3. the instance is left running when an assertion fails: `close` is
       called from the test's `finally`."""

    def __init__(
        self,
        world: "P3World",
        state_dir: Path,
        *,
        start_sha: str | None = None,
        accept_dirs: tuple[Path, ...] = (),
        # 031 Task 12: a B instance (compose on, its orchestrator this brain)
        workflow: str = "b",  # 031 Task 14: B, the one workflow
        brain_factory: Any = None,
        # end 031 Task 12
    ) -> None:
        import sys

        from anyio.from_thread import start_blocking_portal

        from switchboard.config import ValidationConfig, load_config
        from switchboard.evals import mirror
        from switchboard.evals.instance import EvalInstance
        from switchboard.runtimes.fake import FakeRuntime
        from tests.e2e.m4_harness import Agents
        from tests.e2e.m4r_harness import TickGate
        from tests.fakes.check_runner import DirectCheckRunner

        self.w = world
        self.clock = world.clock
        self.state_dir = state_dir
        self.start_sha = start_sha or world.c0
        self.live_config = load_config(world.cfg)
        validation = ValidationConfig.model_validate(
            {
                "commands": [
                    {
                        "name": "unit",
                        "run": [sys.executable, "-m", "pytest", "-q", "-p",
                                "no:cacheprovider", "tests"],
                    }
                ]
            }
        )  # fmt: skip
        self.repo = mirror.prepare_repo(
            self.live_config.repo("fixture"),
            self.start_sha,
            state_dir,
            validation=validation,
        )
        self.mirror = mirror.mirror_path(state_dir, "fixture")
        world.gate = TickGate()  # the eval daemon's tick never runs
        self.runtimes = {"claude": FakeRuntime(), "codex": FakeRuntime()}
        if brain_factory is None:  # 031 Task 14: an orchestrator with no rules
            brain_factory, _ = compose_brains(list)
        self.instance = EvalInstance(
            self.live_config,
            state_dir=state_dir,
            repos=[self.repo],
            accept_dirs=accept_dirs,
            runtimes=self.runtimes,
            check_runner=DirectCheckRunner(),
            monotonic=world.monotonic,
            process_probe=world.probe,
            environ={},
            workflow=workflow,  # 031 Task 12
            brain_factory=brain_factory,  # 031 Task 12
        )
        self._portal_cm = start_blocking_portal()
        self.portal = self._portal_cm.__enter__()
        self._inst_cm = self.portal.wrap_async_context_manager(self.instance)
        try:
            self._inst_cm.__enter__()
        except BaseException:
            self._portal_cm.__exit__(None, None, None)
            raise
        self.core = self.instance.core
        self.manager = self.instance.manager
        self.engine = self.instance.engine
        self.agents = Agents(self)  # type: ignore[arg-type]
        self.wf_id: str | None = None

    def close(self) -> None:
        if self._inst_cm is None:
            return
        cm, self._inst_cm = self._inst_cm, None
        try:
            cm.__exit__(None, None, None)
        finally:
            self._portal_cm.__exit__(None, None, None)

    # --- M4 World's surface, on the eval instance ------------------------------

    def call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        import asyncio

        async def run() -> Any:
            out = fn(*args, **kwargs)
            if asyncio.iscoroutine(out):
                out = await out
            return out

        return self.portal.call(run)

    def settle(self) -> None:
        self.call(self.engine.settle)

    def wait(self, predicate: Any, what: str, seconds: float = 10) -> Any:
        from tests.e2e.m4_harness import World

        return World.wait(self, predicate, what, seconds)  # type: ignore[arg-type]

    def admit(self, title: str, brief: str) -> str:
        got = self.call(self.instance.admit, title=title, repo="fixture", brief=brief)
        assert got.error is None, got.error
        self.wf_id = got.workflow_id
        self.settle()
        return got.task.id

    def step(self, kind: str, state: str | None = None) -> Any:
        from switchboard.workflow import records

        found = [
            s
            for s in self.call(records.steps_of, self.core, self.wf_id)
            if s.kind == kind and (state is None or s.state == state)
        ]
        return found[-1] if found else None

    def run_of(self, step: Any) -> Any:
        from switchboard.workflow import records

        return self.call(records.run_for_step, self.core, step.id)

    def question(self) -> Any:
        from switchboard.workflow import records

        return self.call(records.pending_question, self.core, self.wf_id)

    def answer(self, qid: str, answer: dict) -> None:
        self.call(self.manager.answer, qid, answer, via="api")
        self.settle()

    def workflow(self) -> Any:
        from switchboard.workflow import records

        return self.call(records.get_workflow, self.core, self.wf_id)

    # P3 Task 4 (031 Task 14: Deliver's drive_to_build, tend and latest_head
    # went with it; drive_composed and finish_composed below)
    def prompts(self) -> list[str]:
        """Every prompt the eval instance's runtimes were started or resumed
        with."""
        return [
            prompt
            for rt in self.runtimes.values()
            for _, prompt in (*rt.started, *rt.resumed)
        ]

    # end P3 Task 4

    # 031 Task 12: a composed task in the B instance, the orchestrator's
    # wakes with scripted calls (the brain's world from `compose_brains`)
    def admit_composed(self, title: str, brief: str) -> str:
        got = self.call(
            self.instance.admit_composed, title=title, repo="fixture", brief=brief
        )
        assert got.error is None, got.error
        self.wf_id = got.workflow_id
        return got.task.id

    def brain_wake(
        self, kind: str, task_id: str, calls: list[tuple[str, dict]]
    ) -> list[dict]:
        """One orchestrator wake (`user_message`: the operator's message
        naming the task; else a task wake about it) in which the brain makes
        `calls` through the real tools; their records."""
        from switchboard.orchestrator.agent import WakeEvent
        from tests.e2e.compose_harness import Rule

        brain = self.instance.app.state.orchestrator.brain.w
        rule = Rule(lambda v: v.kind == kind and task_id in v.task_ids, calls)
        before = len(brain.brain_calls)
        brain.compose_script.append(rule)
        try:
            if kind == "user_message":
                self.call(self.instance.wake_composed, task_id, f"step {before}")
            else:
                line = f"task {task_id}: agent wake"
                event = WakeEvent(kind, line, task_ids=(task_id,))
                self.call(self.instance.app.state.orchestrator.submit, event)
            self.wait(
                lambda: len(brain.brain_calls) >= before + len(calls),
                f"the {len(calls)} calls of the {kind} wake",
            )
            self.wait(
                lambda: not self.call(self.instance.orchestrator_busy),
                f"the end of the {kind} turn",
            )
        finally:
            brain.compose_script.remove(rule)
        self.settle()
        return brain.brain_calls[before:]

    def captured(self, task_id: str) -> dict | None:
        from switchboard.evals import capture

        return capture.read_capture(self.instance.capture_dir, task_id)

    # 031 Task 14: Deliver's drive_to_build, for a composed task
    def drive_composed(self, title: str, brief: str) -> tuple[str, str, Path]:
        """Admitted, and the operator's wake spawned its build agent: (the
        task, its agent, the agent's worktree, nothing committed yet)."""
        import json

        task_id = self.admit_composed(title, brief)
        spawn = {"task": task_id, "runtime": "claude", "capability": "build",
                 "brief": "build it"}  # fmt: skip
        [spawned] = self.brain_wake("user_message", task_id, [("spawn_agent", spawn)])
        assert not spawned["is_error"], spawned
        agent = json.loads(spawned["result"])["agent_id"]
        return task_id, agent, Path(self.call(self.core.get_task, agent).worktree)

    def finish_composed(
        self, task_id: str, agent: str, plan_path: str, operator: Any = None
    ) -> list:
        """The agent's committed plan approved by the operator (the eval
        operator `operator` when given), then Core pushes its branch, opens
        the PR and finishes the task with it (the real tools, in a worker
        wake): those three calls' records."""
        from switchboard.orchestrator.policy import TASK_WAKE
        from switchboard.workflow import records

        ask = {"task": task_id, "plan_ref": f"{agent}:{plan_path}"}
        [asked] = self.brain_wake(TASK_WAKE, task_id, [("request_plan_approval", ask)])
        assert not asked["is_error"], asked
        q = self.call(records.pending_question, self.core, self.wf_id)
        assert q is not None, "the plan question"
        if operator is not None:
            self.call(operator.tend_composed, task_id)
            self.settle()
        else:
            self.answer(q.id, {"action": "approve"})
        return self.brain_wake(TASK_WAKE, task_id, [
            ("push_branch", {"task": task_id, "agent_id": agent}),
            ("open_pr", {"task": task_id, "title": "Add mul", "body": "mul()"}),
            ("finish", {"task": task_id, "outcome": "pr",
                        "pr_url": f"eval-capture:{task_id}"}),
        ])  # fmt: skip

    # end 031 Task 14

    def github_calls(self) -> list[str]:
        return github_calls(self.instance)

    # end 031 Task 12


def git_lines(cwd: Path, *args: str) -> list[str]:
    """A test-side git read (no global config) as sorted unique lines."""
    out = git(*args, cwd=cwd)
    return sorted(set(out.split()))


# end P3 Task 3


# 031 Task 12
class EvalBrainWorld:
    """What `compose_harness.ComposeBrain` keeps on its world, for a brain
    inside an eval instance: its script (`compose_script`), every call and
    wake it made, and the tasks and agents its calls created (`$task`,
    `$agent:<n>`). One per instance."""

    def __init__(self, script: list[Any]) -> None:
        self.compose_script = list(script)
        self.compose_wakes: list[dict[str, Any]] = []
        self.compose_refs: dict[str, list[str]] = {"tasks": [], "agents": []}
        self.compose_named: dict[str, str] = {}
        self.brain_prompts: list[str] = []
        self.brain_accounts: list[str | None] = []
        self.brain_calls: list[dict[str, Any]] = []
        self.wake_task_ids: list[tuple[str, ...]] = []
        self.brain_opens: list[str | None] = []
        self.brain_sessions: list[dict[str, Any]] = []  # plan-approval wake tools

    def add_ref(self, refs: str, ident: str) -> None:
        if ident not in self.compose_refs[refs]:
            self.compose_refs[refs].append(ident)


def compose_brains(script: Any) -> tuple[Any, list[EvalBrainWorld]]:
    """An eval instance's brain factory (`Boundaries.brain_factory`): each
    instance's orchestrator is a ComposeBrain calling the real tools, over a
    fresh EvalBrainWorld with `script()`'s rules; and the worlds, in order."""
    worlds: list[EvalBrainWorld] = []

    def factory(tools: Any) -> Any:
        from tests.e2e.compose_harness import ComposeBrain

        bw = EvalBrainWorld(script())
        worlds.append(bw)
        return ComposeBrain(tools, bw)  # type: ignore[arg-type]

    return factory, worlds


def captured_pushes(instance: Any) -> list[dict]:
    """The pushes an instance's compose capture recorded, oldest first."""
    from switchboard.evals import capture

    out: list[dict] = []
    root = instance.capture_dir
    if not root.exists():
        return out
    for path in sorted(root.glob("*/capture.json")):
        out += capture.read_capture(root, path.parent.name).get("pushes", [])
    return sorted(out, key=lambda p: p["seq"])


def github_calls(instance: Any) -> list[str]:
    """The instance's gh calls but the login check (see P3World)."""
    from switchboard.evals.instance import LOGIN_ARGS

    calls = [" ".join(c) for c in instance.gh.calls if c != LOGIN_ARGS]
    log = instance.state_dir / "gh-refused.log"
    if log.exists():
        calls += log.read_text().splitlines()
    return calls


# end 031 Task 12
