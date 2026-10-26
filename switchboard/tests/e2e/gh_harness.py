"""The agents-gh end-to-end harness (core/agent_gh.py, runtimes/gh_guard.py).

`GhWorld` is `FullAccessWorld` (the real ClaudeRuntime with its real
PreToolUse hook and `can_use_tool`, the real CodexRuntime against the
scripted app-server, the real RunManager; `app` full access by default and
`lib` with `full_access: false`, the positive control) with:

- `lib` registered with `github: octo/lib` too, so a registered repo that is
  not the task's own can be named (`-R octo/lib`);
- `helper_titles`: a task with such a title is a helper child
  (`RunManager._is_helper_child`), so its spec is a helper's;
- `compose_titles`: a task with such a title gets a composed read agent's
  spec (`compose_child`; its gh is still `RunManager._spec`'s answer, the
  one `_compose_spec` gives a read agent). A shortcut for the guard
  tables only: real composed agents (spawn_agent, `_compose_spec`, their
  prompts and Codex approvals) are tested in test_agents_gh_compose.py;
- `own_pr(task_id, number)`: the task's delivery adopts PR #number (the
  target-PR kv row, `workflow/targets.target_pr`), read at the next open;
- the fake gh's `agent_writes` state (threads and workflow runs Core looks
  up with the daemon's login).

Ways this harness could make a scenario lie, written down first:
1. the world has no gh_config_dir (then every run has no gh and the deny
   tables pass vacuously): `GhWorld` asserts it;
2. `app` is not full access (the same): asserted at start;
3. a monkeypatched spec carries a gh the real `_spec` never gives: the
   patches change `helper` / `compose_child` only and `RunSpec.__post_init__`
   still narrows `gh`;
4. the fake gh answers a lookup Core never makes: every call is recorded.
"""

import dataclasses
import json
import os
from pathlib import Path
from typing import Any

import yaml

from switchboard.core.runs import RunManager
from switchboard.workflow import records as wrecords
from switchboard.workflow.targets import TARGET_PR_KV
from tests.e2e.fa_harness import FullAccessWorld
from tests.e2e.m4_harness import ARTIFACTS, SLUG

LIB_SLUG = "octo/lib"
SECRET_TOKEN = "gho_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class GhWorld(FullAccessWorld):
    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        path = self.cfg / "repos.yaml"
        data = yaml.safe_load(path.read_text())
        for r in data["repos"]:
            if r["alias"] == "lib":
                r["github"] = LIB_SLUG
        path.write_text(yaml.safe_dump(data))
        self.helper_titles: set[str] = set()
        self.compose_titles: set[str] = set()
        world = self
        real_helper = RunManager._is_helper_child
        real_spec = RunManager._spec

        def _is_helper_child(mgr: RunManager, task: Any) -> bool:
            return task.title in world.helper_titles or real_helper(mgr, task)

        def _spec(mgr: RunManager, run: Any, *, resuming: bool = False) -> Any:
            spec = real_spec(mgr, run, resuming=resuming)
            if mgr.core.get_task(run.task_id).title in world.compose_titles:
                return dataclasses.replace(spec, compose_child=True)
            return spec

        monkeypatch.setattr(RunManager, "_is_helper_child", _is_helper_child)
        monkeypatch.setattr(RunManager, "_spec", _spec)

    def start(self) -> Any:
        client = super().start()
        assert self.config.settings.gh_config_dir == self.gh_dir
        assert self.config.repo("app").github == SLUG
        return client

    # --- own PR and the fake gh -------------------------------------------------

    def own_pr(self, task_id: str, number: int) -> None:
        """The task's own PR is #number: a workflow's target PR, or (031 Task
        14: a manual task, Deliver gone) the PR Core watches for the task,
        on the task's branch."""
        from switchboard.prwatch import store as watch_store

        def write() -> None:
            wf = wrecords.workflow_for_task(self.core, task_id)
            if wf is not None:
                self.core.set_kv(TARGET_PR_KV + wf.id, json.dumps({"number": number}))
                return
            branch = self.core.get_task(task_id).branch or f"sb/{task_id}"
            with self.core.tx():
                # the task's PR moves: its other watches are not its own PR
                self.core.conn.execute(
                    "DELETE FROM pr_watches WHERE task_id = ? AND number != ?",
                    (task_id, number),
                )
                watch, _ = watch_store.start_watch_tx(
                    self.core.conn, slug=SLUG, number=number,
                    url=f"https://github.com/{SLUG}/pull/{number}", task_id=task_id,
                    origin="manual", now=self.core.clock(),
                    settings=self.config.settings.pr_watch,
                )  # fmt: skip
                self.core.conn.execute(
                    "UPDATE pr_watches SET head_ref = ? WHERE id = ?",
                    (branch, watch.id),
                )

        self.call(write)

    def branch_of(self, task_id: str) -> str:
        wf = self.call(wrecords.workflow_for_task, self.core, task_id)
        if wf is None:  # 031 Task 14: a manual task's own branch
            return str(self.call(self.core.get_task, task_id).branch)
        return wf.branch

    # 031 Task 14: the Builder's manual run (a delivery's build before)
    def manual_builder(self, title: str, *, pr: int | None = None) -> tuple[str, str]:
        """A manual build task on `app`, its own PR #`pr` (if any) watched
        before its run opens, then started: (the task id, the run id)."""
        task = self.call(self.core.create_task, title, "app", body="probe", mode="code")
        if pr is not None:
            self.own_pr(task.id, pr)  # on its branch-to-be, sb/<task>
        run = self.call(self.manager.start_task, task.id)
        assert run is not None, f"{title} did not start"
        self.settle()
        return task.id, run.id

    # end 031 Task 14

    def agent_writes(self, **state: Any) -> None:
        self.set_gh(agent_writes=True, **state)

    def gh_calls(self) -> list[list[str]]:
        """The fake gh's argv of every agent-write lookup or write."""
        keep = ("graphql", "actions/runs")
        return [
            c for c in self.gh_state().get("calls", [])
            if c[:1] == ["api"] and any(k in " ".join(c) for k in keep)
        ]  # fmt: skip

    # --- facts --------------------------------------------------------------------

    def spec(self, run_id: str) -> Any:
        return self.manager._spec(self.run_row(run_id))

    def gh_of(self, run_id: str) -> list[Any]:
        """[level, own PR] of the run's spec (None: no gh)."""
        gh = self.spec(run_id).gh
        if gh is None:
            return [None, None]
        pr = gh.own_pr
        return [gh.level, None if pr is None else f"{pr.slug}#{pr.number}"]


def write_steps_artifact(name: str, steps: list[dict]) -> None:
    """A world-less scenario's artifact (World.write_artifact's rule)."""
    path = ARTIFACTS / f"{name}.e2e.json"
    rendered = json.dumps(steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.exists(), f"{path} missing: run with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    assert rendered == path.read_text(), f"{name} differs from the committed artifact"
