"""091: the native tasks end-to-end harness.

`NativeWorld` is the M4 world (the real daemon in-process, a throwaway state
dir and config, a bare "GitHub" remote and the fake gh) plus what the native
scenarios need. The daemon starts on the first call that needs it, so a
scenario can set a repo native first:

- `native_repo(alias="app")`: `task_mode: native` in the world's
  `repos.yaml` (the daemon restarts on it when it is up);
- `admit(goal, **kw)`: `native.service.admit` then `native.service.start`
  (the orchestrator's wiring is a later task), the new task's id;
- `admit_error(goal, **kw)`: the refusal text of an admission that fails;
- `run(task_id)`: the task's newest run, waited for;
- `spec(task_id)`: the spec the fake Claude runtime was started with for
  that run;
- `argv(task_id)` / `argv_of(spec)`: the `ClaudeAgentOptions` fields the
  artifact pins, built by the real `ClaudeRuntime` from the spec (its client
  is a stub that stops before any CLI starts);
- `prompt(task_id)`: the first prompt the task's first session got;
- `reply(task_id, text)`: the session says `text` and ends its turn, as the
  Claude runtime reports it;
- `composed_build_spec()`: the spec of a build run of a repo left composed
  (the lane every other run takes), for the unchanged-behaviour checks;
- `artifact(name)`: records every admitted task's launch facts and writes
  `artifacts/<name>.e2e.json`.

Ways this harness could make a scenario lie, written down before the code:
1. `spec`, `run` or `prompt` read a spec or run of another task (the fake
   runtime's list holds every task's starts);
2. `run`/`spec` return an old run after a resume or a second start, so a
   scenario checks a session that is no longer the task's;
3. a composed repo is silently configured native (or a native one is
   not), so "unchanged" compares the native lane with itself;
4. `argv_of` builds options some other way than the runtime does, so the
   flags it reports are not what the CLI would get.
Each method below checks its own: it filters by the task's run ids, takes
the newest run and requires exactly one start for it, asserts the repo's
task mode through `config.repo_task_mode`, and calls `ClaudeRuntime._open`.

091 Task 7: `NativeOrchestratorWorld` (at the end) is a NativeWorld that
also carries the scripted orchestrator (`ComposeBrain`, as `NativeBrain`)
and the fake Linear (`ComposeLinearWorld`'s). Ways it could lie, first:
5. `last_task` names a task the scenario did not open (an older one, or a
   child), so a check reads another task's brief;
6. `linear_created` counts issues the scenario seeded itself as ones the
   orchestrator created (or misses one created through `SbIssueCreate`);
7. `$issue` resolves to an issue the call did not create (a stale ref), so
   `open_task` opens a ticket the jam did not end in;
8. `compose_wakes_for` misses a compose wake still in flight, so "no compose
   wake" holds only because it was read too early.
`last_task` reads the newest top-level task row and asserts it is new since
the last one it returned; `linear_created` excludes every issue `issue()`
seeded; `$issue` is set from the create_issue call's own result, only when
it succeeded; `compose_wakes_for` settles the compose wakes first.
"""

import contextlib
from pathlib import Path
from typing import Any

import yaml

from switchboard.config import repo_task_mode
from switchboard.core.models import Run
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime
from tests.e2e.m4_harness import World


class _Opened(Exception):
    """The stub client's connect: the options are built, no CLI starts."""


class _StubClient:
    def __init__(self, options: Any) -> None:
        self.options = options

    async def connect(self) -> None:
        raise _Opened

    async def disconnect(self) -> None:
        return None


class NativeWorld(World):
    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        self.admitted: list[str] = []

    # --- the daemon -------------------------------------------------------------

    def up(self) -> None:
        if self.client is None:
            self.start()

    def native_repo(self, alias: str = "app") -> None:
        path = self.cfg / "repos.yaml"
        data = yaml.safe_load(path.read_text())
        [entry] = [r for r in data["repos"] if r["alias"] == alias]
        entry["task_mode"] = "native"
        path.write_text(yaml.safe_dump(data))
        if self.client is not None:
            self.restart()
        self.up()
        assert repo_task_mode(self.config, alias) == "native"

    # --- acting -----------------------------------------------------------------

    def _admit(self, goal: str, **kw: Any) -> Any:
        from switchboard.native import service as native_service

        self.up()
        kw.setdefault("title", goal)
        kw.setdefault("repo", "app")
        kw.setdefault("linear_id", None)
        kw.setdefault("reviewers", None)
        kw.setdefault("direct", False)
        kw.setdefault("origin", "test")
        return self.call(native_service.admit, self.core, self.config, goal=goal, **kw)

    def admit(self, goal: str, **kw: Any) -> str:
        from switchboard.native import service as native_service

        task = self._admit(goal, **kw)
        assert repo_task_mode(self.config, task.repo) == "native", task.repo
        self.call(native_service.start, self.manager, task.id)
        self.admitted.append(task.id)
        return str(task.id)

    def admit_error(self, goal: str, **kw: Any) -> str:
        try:
            task = self._admit(goal, **kw)
        except ValueError as exc:
            return str(exc)
        raise AssertionError(f"admitted {task.id}, expected a refusal")

    def reply(self, task_id: str, text: str) -> None:
        run = self.run(task_id)
        rt = self.fake(run.runtime)
        self.call(rt.say, run.id, text)
        self.call(self.manager.turn_finished, run.id, text)

    # --- reading ----------------------------------------------------------------

    def runs(self, task_id: str) -> list[Run]:
        """The task's runs, oldest first."""
        return list(reversed(self.call(self.core.list_runs, task_id=task_id)))

    def run(self, task_id: str) -> Run:
        self.wait(lambda: self.runs(task_id), f"a run of {task_id}")
        run = self.runs(task_id)[-1]
        assert run.task_id == task_id
        return run

    def _started(self, run_id: str) -> tuple[RunSpec, str]:
        rows = [(s, p) for s, p in self.fake("claude").started if s.run_id == run_id]
        assert len(rows) == 1, f"run {run_id} started {len(rows)} sessions"
        return rows[0]

    def spec(self, task_id: str) -> RunSpec:
        run = self.run(task_id)
        self.wait(
            lambda: any(s.run_id == run.id for s, _ in self.fake("claude").started),
            f"the session of {run.id}",
        )
        return self._started(run.id)[0]

    def prompt(self, task_id: str) -> str:
        first = self.runs(task_id)[0]
        return self._started(first.id)[1]

    def argv_of(self, spec: RunSpec) -> dict:
        built: list[Any] = []

        def factory(options: Any) -> _StubClient:
            built.append(options)
            return _StubClient(options)

        rt = ClaudeRuntime(client_factory=factory)

        async def open_() -> None:
            with contextlib.suppress(_Opened):
                await rt._open(spec, None)

        self.call(open_)
        [o] = built
        out: dict[str, Any] = {
            "setting_sources": o.setting_sources,
            "strict_mcp_config": o.strict_mcp_config,
            "permission_mode": o.permission_mode,
            "system_prompt": o.system_prompt,
            "plugins": [p["path"] for p in o.plugins],
            "model": o.model,
            "effort": o.effort,
        }
        if o.tools is not None:
            out["tools"] = list(o.tools)
        if o.disallowed_tools:
            out["disallowed_tools"] = list(o.disallowed_tools)
        return out

    def argv(self, task_id: str) -> dict:
        return self.argv_of(self.spec(task_id))

    def composed_build_spec(self) -> RunSpec:
        """A build run of "app" while it is composed: a plain code task's
        first run, its spec as the fake runtime got it."""
        self.up()
        assert repo_task_mode(self.config, "app") == "composed"
        task = self.call(self.core.create_task, "Composed build", "app", mode="code")
        self.call(self.manager.start_task, task.id, runtime="claude")
        return self.spec(task.id)

    # --- the artifact -----------------------------------------------------------

    def artifact(self, name: str) -> None:
        from switchboard.native import store as native_store

        for task_id in self.admitted:
            spec, argv = self.spec(task_id), self.argv(task_id)
            row = self.call(native_store.for_task, self.core, task_id)
            assert row is not None
            events = [
                {k: v for k, v in e.items() if k != "at"}
                for e in self.call(self.core.events_for, "task", task_id)
                if e["kind"].startswith("native.")
            ]
            self.record(
                "native task launched",
                task=task_id,
                row={
                    "brief": row.brief,
                    "reviewers": list(row.reviewers),
                    "direct": row.direct,
                },
                events=events,
                spec={
                    "native_lane": spec.native_lane,
                    "crew_lane": spec.crew_lane,
                    "full_access": spec.full_access,
                    "skip_permissions": spec.skip_permissions,
                    "no_ask": spec.no_ask,
                    "gh": spec.gh,
                    "tools": list(spec.tools),
                    "skills": list(spec.skills),
                    "plugins": list(spec.plugins),
                    "model": spec.model,
                    "effort": spec.effort,
                },
                argv={k: v for k, v in argv.items() if k != "system_prompt"},
                system_prompt=argv["system_prompt"],
                prompt=self.prompt(task_id),
            )
        self.write_artifact(name)


# 091 Task 7: the orchestrator hands off (spec 2026-11-25-091 §9)
from tests.e2e import m4_harness  # noqa: E402
from tests.e2e.compose_harness import (  # noqa: E402
    ComposeBrain,
    ComposeLinearWorld,
    WakeView,
)


class NativeBrain(ComposeBrain):
    """ComposeBrain; a create_issue that succeeded names `$issue` (its
    identifier) for the wake's later calls."""

    async def scripted_call(self, name: str, args: dict, view: WakeView) -> None:
        before = len(self.w.brain_calls)
        await super().scripted_call(name, args, view)
        if name != "create_issue" or len(self.w.brain_calls) <= before:
            return
        rec = self.w.brain_calls[before]
        if rec["tool"] == "create_issue" and not rec["is_error"]:
            import json

            self.w.compose_named["$issue"] = json.loads(rec["result"])["identifier"]


class NativeOrchestratorWorld(NativeWorld, ComposeLinearWorld):
    """NativeWorld with the scripted orchestrator and the fake Linear (091
    Task 7 fix: team 1ALL, "All Hands", on `app`; ENG and OPS as LinearWorld
    adds them; WEB and API both named "Shared")."""

    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        # 091 Task 7 fix: `app` routes the operator's own team, 1ALL (a key
        # that starts with a digit); ENG and OPS stay; two teams share a name
        kw.setdefault("linear_team", "1ALL")
        super().__init__(tmp_path, monkeypatch, **kw)
        self.linear_fake.add_team("1ALL", name="All Hands")
        self.linear_fake.add_team("WEB", name="Shared")
        self.linear_fake.add_team("API", name="Shared")
        # end 091 Task 7 fix
        monkeypatch.setattr(m4_harness, "ScriptedBrain", NativeBrain)
        self._seeded: set[str] = set()
        self._last_task: str | None = None

    def native_repo(
        self, alias: str = "app", reviewers: list[str] | None = None
    ) -> None:
        if reviewers is not None:
            path = self.cfg / "repos.yaml"
            data = yaml.safe_load(path.read_text())
            [entry] = [r for r in data["repos"] if r["alias"] == alias]
            entry["reviewers"] = list(reviewers)
            path.write_text(yaml.safe_dump(data))
        super().native_repo(alias)

    def issue(self, title: str, **kw: Any) -> Any:
        got = super().issue(title, **kw)
        self._seeded.add(got.id)
        return got

    # --- reading ----------------------------------------------------------------

    def last_task(self) -> str:
        """The newest top-level task; a native one joins the artifact."""
        from switchboard.native import store as native_store

        self.settle()
        row = self.call(
            lambda: self.core.conn.execute(
                "SELECT id FROM tasks WHERE parent_id IS NULL"
                " ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        )
        assert row is not None, "no task"
        task_id = str(row["id"])
        assert task_id != self._last_task, f"no new task since {task_id}"
        self._last_task = task_id
        native = self.call(native_store.for_task, self.core, task_id)
        if native is not None and task_id not in self.admitted:
            self.admitted.append(task_id)
        return task_id

    def native(self, task_id: str) -> Any:
        from switchboard.native import store as native_store

        return self.call(native_store.for_task, self.core, task_id)

    def linear_created(self) -> list[tuple[str, str, str]]:
        """(team, title, description) of each issue made in Linear that the
        scenario did not seed, oldest first."""
        issues = self.linear_fake.issues.values()
        made = sorted(
            (i for i in issues if i["id"] not in self._seeded), key=lambda i: i["seq"]
        )
        return [(i["team"], i["title"], i["description"]) for i in made]

    def compose_wakes_for(self, task_id: str) -> list[str]:
        """The compose wakes (their reasons) the orchestrator got about the
        task, after every one submitted has arrived."""
        self.settle_wakes()
        return [
            str(x["reason"])
            for x in self.compose_wakes
            if x["reason"] and task_id in x["task_ids"]
        ]


# end 091 Task 7
