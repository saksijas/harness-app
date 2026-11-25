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
- `tool(task_id, name, args)`: the session calls a worker tool as the real
  runtime does (`worker_tools.park_body`, then `RunManager.pair_tool`); what
  Core tells it (091 Task 4);
- `served_tools(spec)`: the tool names the real `ClaudeRuntime` serves from
  `switchboard_worker` for that spec (091 Task 4);
- `native(task_id)`, `native_prs(task_id)`, `events(task_id, kind)`,
  `rows(sql, *args)`: readers (091 Task 4);
- `advance(minutes=...)`, `stall_tick()`, `stalls(task_id)`: the clock and the
  heartbeat's stall check (the run ids it acted on), heartbeat 20 minutes;
- `sent_texts(task_id)`, `telegram_texts()`: what Core sent into the task's
  sessions, and the first line of each Telegram message;
- `ask(task_id)`: the session raises an AskUserQuestion-style decision;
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
5. (091 Task 4) `sent_texts` reads another task's or an older run's sends, or
   `stalls` counts a stall of another task, so "nothing sent" passes while the
   nudge went elsewhere;
6. `tool` calls Core's handler with a body the real tool would have refused
   (it validates through `worker_tools.park_body` first), or serves `park` to
   a run that has no such tool (`served_tools` reads the real server);
7. `advance` moves the clock but the stall check has no heartbeat (the world
   would pass "no stall" for a task that was never judged): the control
   scenario shows an unparked running native task stalls at the same time;
8. (091 Task 2) a fixture "original checkout" or "user setup" is the world's
   real repo or a real `~/.claude`, so a test links (or breaks) a directory
   it does not own: both are built under the world's temp dir only;
9. the worktree a test inspects is not the task's own (`worktree` reads the
   task row, never a guessed path), and "no links" passes on a worktree that
   was never set up.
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
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import yaml

from switchboard.config import repo_task_mode
from switchboard.core.models import Run
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime
from tests.e2e.m4_harness import World, git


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
        # 091 Task 4: the heartbeat judges a running run after 20 quiet minutes
        cfg = self.cfg / "switchboard.yaml"
        data = yaml.safe_load(cfg.read_text())
        data["heartbeat"] = {"silent_minutes": 20}
        cfg.write_text(yaml.safe_dump(data))
        self._stalled: list[str] = []
        # end 091 Task 4

    # --- the daemon -------------------------------------------------------------

    def up(self) -> None:
        if self.client is None:
            self.start()

    def native_repo(
        self, alias: str = "app", agent_setup_from: Path | None = None
    ) -> None:
        path = self.cfg / "repos.yaml"
        data = yaml.safe_load(path.read_text())
        [entry] = [r for r in data["repos"] if r["alias"] == alias]
        entry["task_mode"] = "native"
        if agent_setup_from is not None:  # 091 Task 2
            entry["agent_setup_from"] = str(agent_setup_from)
        path.write_text(yaml.safe_dump(data))
        if self.client is not None:
            self.restart()
        self.up()
        assert repo_task_mode(self.config, alias) == "native"

    # --- 091 Task 2: the operator's setup, built under the world's temp dir ----

    def original_checkout(self) -> Path:
        root = self.tmp / "original"
        for rel, text in {
            ".claude/skills/x/SKILL.md": "x",
            ".claude/rules/a.md": "a",
            ".claude/settings.local.json": "{}",
            ".claude/worktrees/w/big": "big",
            ".claude/logs/l": "l",
            ".claude/scheduled_tasks.lock": "",
            ".mcp.json": "{}",
        }.items():
            f = root / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        # the operator's global ignore, as the worktree sees it
        exclude = self.repo_path / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        have = exclude.read_text() if exclude.exists() else ""
        exclude.write_text(have + ".mcp.json\n")
        self.original = root
        return root

    def user_setup(self, plugins: list[str] | None = None) -> Path:
        u = self.user_dir = self.tmp / "user-claude"
        for rel, text in {
            "skills/s1/SKILL.md": "s1",
            "hooks/h.py": "pass",
            "CLAUDE.md": "@RTK.md\n",
            "RTK.md": "rtk",
            "settings.json": json.dumps(
                {
                    "hooks": {"Stop": []},
                    "env": {"A": "1"},
                    "permissions": {"allow": []},
                    "model": "opus",
                }
            ),
        }.items():
            f = u / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        rows = {}
        for v in ("5.1.0", "6.4.2"):
            d = u / "plugins/cache/m/sp" / v
            d.mkdir(parents=True)
            rows.setdefault("sp@m", []).append({"version": v, "installPath": str(d)})
        (u / "plugins/installed_plugins.json").write_text(
            json.dumps({"version": 2, "plugins": rows})
        )
        self.set_native(user_setup_from=str(u), plugins=plugins or [])
        return u

    def set_native(self, **kw: Any) -> None:
        path = self.cfg / "switchboard.yaml"
        data = yaml.safe_load(path.read_text())
        data.setdefault("native", {}).update(kw)
        path.write_text(yaml.safe_dump(data))
        if self.client is not None:
            self.restart()

    def account_has(self, *rels: str) -> None:
        for acc in (self.tmp / "accounts").iterdir():
            for rel in rels:
                (acc / rel).mkdir(parents=True, exist_ok=True)

    def worktree(self, task_id: str) -> Path:
        run = self.run(task_id)
        assert run.worktree and Path(run.worktree).is_dir()
        return Path(run.worktree)

    def git(self, cwd: Path, *args: str) -> str:
        return git(*args, cwd=cwd)

    def admit_refused(self, goal: str, **kw: Any) -> tuple[str, str]:
        """(task id, refusal text) of a start the daemon refuses."""
        from switchboard.core.runs import RuntimeUnavailable
        from switchboard.native import service as native_service

        task = self._admit(goal, **kw)
        try:
            self.call(native_service.start, self.manager, task.id)
        except RuntimeUnavailable as exc:
            return str(task.id), str(exc)
        raise AssertionError(f"{task.id} started, expected a refusal")

    def task_events(self, task_id: str, kind: str) -> list[dict]:
        return [
            e
            for e in self.call(self.core.events_for, "task", task_id)
            if e["kind"] == kind
        ]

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

    # 091 Task 4
    def tool(self, task_id: str, name: str, args: dict) -> str:
        from switchboard.runtimes import worker_tools

        run = self.run(task_id)
        assert name in self.served_tools(self.spec(task_id)), f"{name} is not served"
        try:
            body = worker_tools.park_body(args)
        except ValueError as exc:
            return f"invalid {name} call: {exc}"
        return str(self.call(self.manager.pair_tool, run.id, name, body))

    def ask(self, task_id: str, question: str = "Which name?") -> Any:
        from tests.e2e.m4_harness import ask_worker

        body = {"question": question, "options": ["alpha", "beta"]}
        return ask_worker(self, self.run(task_id).id, "decision", body)

    def advance(self, *, minutes: float) -> None:
        self.clock.advance(timedelta(minutes=minutes))

    def stall_tick(self) -> None:
        self._stalled += self.call(self.manager.check_stalls)

    def stalls(self, task_id: str) -> list[str]:
        mine = {r.id for r in self.runs(task_id)}
        return [r for r in self._stalled if r in mine]

    def sent_texts(self, task_id: str) -> list[str]:
        mine = {r.id for r in self.runs(task_id)}
        return [t for r, t, _ in self.fake("claude").sent if r in mine]

    def served_tools(self, spec: RunSpec) -> list[str]:
        """The tools the real runtime serves from `switchboard_worker`."""
        built: list[Any] = []

        def factory(options: Any) -> _StubClient:
            built.append(options)
            return _StubClient(options)

        rt = ClaudeRuntime(client_factory=factory)

        async def go() -> list[str]:
            with contextlib.suppress(_Opened):
                await rt._open(spec, None)
            [o] = built
            server = (o.mcp_servers or {}).get("switchboard_worker")
            if server is None:
                return []
            entry = server["instance"].get_request_handler("tools/list")
            got = await entry.handler(None, None)
            return sorted(t.name for t in got.tools)

        return self.call(go)

    def native(self, task_id: str) -> Any:
        from switchboard.native import store as native_store

        got = self.call(native_store.for_task, self.core, task_id)
        assert got is not None
        return got

    def rows(self, sql: str, *args: Any) -> list[dict]:
        return [
            dict(r)
            for r in self.call(lambda: self.core.conn.execute(sql, args).fetchall())
        ]

    def native_prs(self, task_id: str) -> list[dict]:
        return self.rows(
            "SELECT slug, number, url, role, draft FROM native_prs WHERE task_id = ?"
            " ORDER BY opened_at, number",
            task_id,
        )

    def task_events(self, task_id: str, kind: str) -> list[dict]:
        return [
            {k: v for k, v in e.items() if k != "at"}
            for e in self.call(self.core.events_for, "task", task_id)
            if e["kind"] == kind
        ]

    # end 091 Task 4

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
            "settings": o.settings,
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
