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
- `native(task_id)`, `native_pr_rows(task_id)`, `task_events(task_id, kind)`,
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
10. `last_task` names a task the scenario did not open (an older one, or a
   child), so a check reads another task's brief;
11. `linear_created` counts issues the scenario seeded itself as ones the
   orchestrator created (or misses one created through `SbIssueCreate`);
12. `$issue` resolves to an issue the call did not create (a stale ref), so
   `open_task` opens a ticket the jam did not end in;
13. `compose_wakes_for` misses a compose wake still in flight, so "no compose
   wake" holds only because it was read too early.
`last_task` reads the newest top-level task row and asserts it is new since
the last one it returned; `linear_created` excludes every issue `issue()`
seeded; `$issue` is set from the create_issue call's own result, only when
it succeeded; `compose_wakes_for` settles the compose wakes first.

091 Task 3: the session's own Bash and its PRs.
- `session_commits(task_id, files, branch=)`: the session makes `branch` in
  its worktree and commits `files` on it; `head(task_id)` its HEAD;
- `bash(task_id, command)` / `hook_answer(spec, command)`: the session runs
  `command` in Bash: the runtime's `tool_use`, the REAL ClaudeRuntime's
  PreToolUse hook (built for the run's spec with the world's RunManager as
  its callbacks), then, when allowed, the line really runs in the worktree
  (the operator's `origin` is the "GitHub" bare remote, his gh the fake gh)
  and its output is the `tool_result`. A `Bash` (allowed, reason, output);
- `session_opens_pr(task_id, head=, draft=)`: `gh pr create` through
  `bash`; the fake gh prints the URL. Waits until the PR is recorded or its
  failure is; returns {number, url, command, allowed, output};
- `native_prs`, `watch_for(pr)`, `task_events(task_id, kind)` (Task 4's),
  `record_again(task_id, url)`.
Ways these could lie, written first:
14. the hook is asked with a spec the run never had (so the floor it shows
   is not the session's): `bash` takes the spec the fake runtime started;
15. `can_use_tool` is asked when the CLI would not (the native lane bypasses
   permissions: only the hook decides), hiding a hook that allows what it
   should not: `bash` asserts skip_permissions and asks the hook only;
16. a denied line still runs (a refused push reaching the remote): `bash`
   runs the line only on the hook's allow;
17. GitHub serves PR reads the fake never had: `_github_follows` writes each
   created PR's read row from the bare remote (its files are git's diff),
   the only thing the fake gh does not do itself.
Fix round 3 (the pre-push hook): `bash` runs a line with the session's git
environment as the runtime builds it (`worktrees.build_git_env`, then
`push_hook.pin_hooks` with the run's hooks directory), so the hook git runs
is the one a session gets; `remote_refs`, `someone_pushes`, `repo_hook`.
18. a native repo's checkout has an `origin` (the bare remote), as the
   operator's own checkout does; the daemon's own git calls never use it
   (they name the URL), and only native worlds set it;
19. a hook test that passes because git never ran the hook (the pin missing
   from the env): the refusal texts are asserted in git's own output.
091 Task 5: GitHub's side of a session's PR and the watcher's pass.
- `review(pr, by, state, body=, association=)`, `comment(pr, by, body,
  association=)`: an item on the fake's read row (`last_item_link` its
  GitHub link); `ci(pr, failed=, passed=)`, `conflict(pr)` (mergeStateStatus
  DIRTY), `merge(pr)`, `close(pr)`;
- `poll()`: one forced pass of the daemon's own PR watcher over every live
  watch, then one `native_wakes` tick (`wakes.deliver_due`); the task ids
  woken;
- `plan_pr_out_and_parked`, `impl_pr_out_and_parked`, `session_parks(task,
  on=pr)`, `wakes(task)`, `resumed_texts(task)`.
Ways these could lie, written first:
20. an item is injected on a PR the watch does not hold (or that GitHub never
   had), so "no wake" passes because nothing read it: `_gh_row` asserts a
   live watch of the PR and its read row;
21. `poll` delivers without a watcher pass (or after a failed one), so a wake
   seems to come from GitHub when it came from an earlier row: every pass
   is forced through `poller.poll_one` and must end `ok` or `stopped`;
22. a reopened session's text is looked for in `sent` only (a session closed
   by a restart is resumed, not sent to): `resumed_texts` reads the resumes.
23. (fix 1) "the session's own reply does not wake it" passes only because
   the watcher's login is the session's: `watcher_login` gives the daemon
   another login before its first pass, and the test asserts the login the
   poller read.
24. (fix 2) `stop_all` stands in for crew's link, so a test could pass on a
   stop-all RunManager never reads: it sets the attribute `send` checks
   (`crew.stop_all_on`), and the test shows a core wake is refused.
"""

import contextlib
import json
import os
import subprocess
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import yaml

from switchboard.config import repo_task_mode
from switchboard.core.models import Run
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime
from tests.e2e.m4_harness import SLUG, World, commit_files, git, git_env


# 091 Task 3
@dataclass(frozen=True)
class Bash:
    """A session's Bash call: the hook's answer and, when it ran, its output."""

    allowed: bool
    reason: str
    output: str


# end 091 Task 3


# 091 Task 5 fix 2
class _StopAllCrew:
    """The crew link with stop-all on: the gate refuses every start, only the
    operator's own words reach a run (RunManager.send)."""

    stop_all_on = True

    async def check(self, *a: Any, **k: Any) -> Any:
        return None

    async def refusal(self, *a: Any, **k: Any) -> str | None:
        return "stop-all is on"

    async def stopped(self, run_id: str) -> None:
        return None

    async def sweep(self, manager: Any) -> None:
        return None


# end 091 Task 5 fix 2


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
        # fix round 3: the operator's checkout has its origin (way 18), set
        # before the daemon first records the repo's .git/config
        git("remote", "add", "origin", str(self.bare), cwd=self.repo_path)
        git("fetch", "-q", "origin", cwd=self.repo_path)
        # end fix round 3

    # --- the daemon -------------------------------------------------------------

    def up(self) -> None:
        if self.client is None:
            self.start()

    def native_repo(
        self,
        alias: str = "app",
        agent_setup_from: Path | None = None,
        agent_reviewers: list[str] | None = None,  # 091 Task 5
    ) -> None:
        # 091 Task 5: `native.agent_reviewers`, written before the (re)start
        if agent_reviewers is not None:
            client, self.client = self.client, None
            try:
                self.set_native(agent_reviewers=list(agent_reviewers))
            finally:
                self.client = client
        # end 091 Task 5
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

    def native_pr_rows(self, task_id: str) -> list[dict]:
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

    # fix round 4
    def env_of(self, spec: RunSpec) -> dict[str, str]:
        """The env the real ClaudeRuntime hands the CLI for `spec` (built by
        `_open`, as argv_of builds its options)."""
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
        return dict(o.env)

    @staticmethod
    def config_pairs(env: dict[str, str]) -> list[tuple[str, str]]:
        """git's GIT_CONFIG_* pairs in `env`, in order."""
        n = int(env.get("GIT_CONFIG_COUNT") or 0)
        return [
            (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(n)
        ]

    # end fix round 4

    def composed_build_spec(self) -> RunSpec:
        """A build run of "app" while it is composed: a plain code task's
        first run, its spec as the fake runtime got it."""
        self.up()
        assert repo_task_mode(self.config, "app") == "composed"
        task = self.call(self.core.create_task, "Composed build", "app", mode="code")
        self.call(self.manager.start_task, task.id, runtime="claude")
        return self.spec(task.id)

    # 091 Task 3: the session's own Bash and its PRs ---------------------------

    def _worktree(self, task_id: str) -> Path:
        return Path(self.run(task_id).worktree or "")

    def head(self, task_id: str) -> str:
        return git("rev-parse", "HEAD", cwd=self._worktree(task_id))

    def session_commits(
        self, task_id: str, files: dict[str, str], *, branch: str
    ) -> str:
        wt = self._worktree(task_id)
        git("checkout", "-q", "-b", branch, cwd=wt)
        return commit_files(wt, files, "change", self.clock)

    def _session_env(self, spec: RunSpec | None = None) -> dict[str, str]:
        """The operator's shell: his gh (the fake, on PATH, with the world's
        state) and, for a session, the git environment the runtime gives it
        (the build pin, the native hooks directory in it)."""
        from switchboard.core import worktrees
        from switchboard.native import push_hook

        env = {**os.environ, **git_env(self.clock), "GH_CONFIG_DIR": str(self.gh_dir)}
        if spec is not None:
            pin = worktrees.build_git_env(
                spec.git_dir, spec.cwd, full_access=spec.full_access
            )
            if spec.native_hooks_dir is not None:  # as runtimes/claude.py does
                pin = push_hook.pin_hooks(
                    push_hook.operator_credentials(pin), spec.native_hooks_dir
                )
            env.update(pin)
        return env

    def _options(self, spec: RunSpec) -> Any:
        """The real ClaudeRuntime's options for `spec` (a capturing client:
        no CLI starts), its callbacks the world's RunManager."""
        cache = self.__dict__.setdefault("_hook_options", {})
        if spec.run_id in cache:
            return cache[spec.run_id]
        from tests.e2e.m4s_harness import CapturingClient

        clients: list[CapturingClient] = []

        def capture(options: Any) -> CapturingClient:
            clients.append(CapturingClient(options))
            return clients[-1]

        rt = ClaudeRuntime.for_config(self.config, client_factory=capture)
        rt.callbacks = self.manager
        self.call(rt.start, spec, "brief")
        cache[spec.run_id] = clients[-1].options
        return cache[spec.run_id]

    def _hook(self, spec: RunSpec, command: str) -> tuple[bool, str]:
        options = self._options(spec)
        tool_input = {"command": command}
        matchers = (options.hooks or {}).get("PreToolUse") or []
        assert matchers, "the run has no PreToolUse hook"
        for matcher in matchers:
            for hook in matcher.hooks:
                out = self.call(
                    hook,
                    {"tool_name": "Bash", "tool_input": tool_input,
                     "hook_event_name": "PreToolUse"},
                    "tu_native", {"signal": None},
                )  # fmt: skip
                got = (out or {}).get("hookSpecificOutput") or {}
                if got.get("permissionDecision") in ("deny", "ask"):
                    return False, str(got.get("permissionDecisionReason", ""))
        return True, ""

    def hook_answer(self, spec: RunSpec, command: str) -> Bash:
        """The hook's answer for `command` in the run of `spec`; nothing runs."""
        allowed, reason = self._hook(spec, command)
        return Bash(allowed, reason, "")

    def bash(self, task_id: str, command: str) -> Bash:
        spec = self.spec(task_id)
        assert spec.native_lane and spec.skip_permissions, "not the native lane"
        n = self.__dict__.get("_tool_n", 0) + 1
        self.__dict__["_tool_n"] = n
        tool_id, tool_input = f"tu_native_{n}", {"command": command}
        self.call(self.manager.tool_use, spec.run_id, "Bash", tool_input, tool_id)
        allowed, reason = self._hook(spec, command)
        if not allowed:
            self.call(self.manager.tool_result, spec.run_id, tool_id, reason, True)
            return Bash(False, reason, "")
        got = subprocess.run(
            ["bash", "-c", command], cwd=self._worktree(task_id),
            env=self._session_env(spec), capture_output=True, text=True, timeout=60,
        )  # fmt: skip
        self._github_follows()
        output = got.stdout + got.stderr
        self.call(
            self.manager.tool_result, spec.run_id, tool_id, output, got.returncode != 0
        )
        return Bash(True, "", output)

    def _github_follows(self) -> None:
        """GitHub's read rows (`pr_reads`) for each PR the fake gh created:
        its files are the bare remote's diff from the base."""
        state = self.gh_state()
        rows = state.get("pr_reads") or {}
        for pr in state["prs"]:
            key = f"{pr['repo']}#{pr['number']}"
            if key in rows:
                continue
            diff = git(
                "--git-dir", str(self.bare), "diff", "--name-only",
                f"{pr['base']}...{pr['headRefOid']}", cwd=self.tmp,
            )  # fmt: skip
            rows[key] = {
                "number": pr["number"], "url": pr["url"], "state": pr["state"],
                "title": pr.get("title"),  # 091 Task 8
                "headRefOid": pr["headRefOid"], "baseRefName": pr["base"],
                "headRefName": pr["head"], "author": pr["author"],
                "isDraft": pr["isDraft"], "mergedAt": None,
                "isCrossRepository": False, "live_head": pr["head"],
                "files": [{"path": p} for p in diff.splitlines() if p],
            }  # fmt: skip
        self.set_gh(pr_reads=rows)

    def session_opens_pr(
        self, task_id: str, *, head: str, draft: bool = False, then: str = ""
    ) -> dict[str, Any]:
        command = (
            f"gh pr create --repo {SLUG} --head {head} --base main"
            f' --title {head} --body "the plan"' + (" --draft" if draft else "")
        ) + (f" && {then}" if then else "")
        got = self.bash(task_id, command)
        assert got.allowed, got.reason
        from switchboard.native.prs import URL

        m = URL.search(got.output)
        assert m is not None, got.output
        number = int(m.group(2))
        self.wait(
            lambda: any(p.number == number for p in self.native_prs(task_id))
            or any(e["url"] == m.group(0)
                   for e in self.task_events(task_id, "native.pr_record_failed"))
            # 091 final fix C2: a PR refused as not the session's ends the wait
            or any(e["url"] == m.group(0)
                   for e in self.task_events(task_id, "native.pr_not_ours")),
            f"PR #{number} recorded",
        )  # fmt: skip
        return {
            "number": number, "url": m.group(0), "command": command,
            "allowed": got.allowed, "output": got.output,
        }  # fmt: skip

    # fix round 1
    def someone_opens_pr(self, head: str, files: dict[str, str]) -> dict[str, Any]:
        """Someone else's PR on the "GitHub" repo: `head` pushed from the
        seed checkout, opened with the fake gh (never through a session)."""
        git("checkout", "-q", "-b", head, "main", cwd=self.src)
        commit_files(self.src, files, "someone's change", self.clock)
        git("push", "-q", str(self.bare), head, cwd=self.src)
        git("checkout", "-q", "main", cwd=self.src)
        got = subprocess.run(
            ["gh", "pr", "create", "--repo", SLUG, "--head", head, "--base", "main",
             "--title", head],
            env=self._session_env(), capture_output=True, text=True, timeout=60,
        )  # fmt: skip
        assert got.returncode == 0, got.stderr
        self._github_follows()
        from switchboard.native.prs import URL

        m = URL.search(got.stdout)
        assert m is not None, got.stdout
        return {"number": int(m.group(2)), "url": m.group(0)}

    # end fix round 1

    # fix round 3
    def remote_refs(self) -> dict[str, str]:
        out = git(
            "--git-dir", str(self.bare), "for-each-ref",
            "--format=%(refname) %(objectname)", cwd=self.tmp,
        )  # fmt: skip
        return dict(line.split(" ", 1) for line in out.splitlines() if line)

    def someone_pushes(self, branch: str, files: dict[str, str]) -> str:
        """Someone else moves `branch` on the "GitHub" remote; its new SHA."""
        git("fetch", "-q", str(self.bare), f"+refs/heads/{branch}:refs/heads/{branch}",
            cwd=self.src)  # fmt: skip
        git("checkout", "-q", branch, cwd=self.src)
        sha = commit_files(self.src, files, "someone's push", self.clock)
        git("push", "-q", str(self.bare), branch, cwd=self.src)
        git("checkout", "-q", "main", cwd=self.src)
        return sha

    def repo_hook(self, name: str, body: str) -> None:
        """The repo's own hook (its hooks directory), before a task starts."""
        hook = self.repo_path / ".git" / "hooks" / name
        hook.write_text("#!/bin/sh\n" + body)
        hook.chmod(0o755)

    # end fix round 3

    def native_prs(self, task_id: str) -> list[Any]:
        from switchboard.native import store as native_store

        return list(self.call(native_store.prs, self.core, task_id))

    def watch_for(self, pr: dict[str, Any]) -> dict[str, Any]:
        def read() -> dict[str, Any]:
            row = self.core.conn.execute(
                "SELECT * FROM pr_watches WHERE slug = ? AND number = ?",
                (SLUG, pr["number"]),
            ).fetchone()
            assert row is not None, f"no watch of PR #{pr['number']}"
            return dict(row)

        return self.call(read)

    def record_again(self, task_id: str, url: str) -> Any:
        from switchboard.native import prs as native_prs

        return self.call(native_prs.record, self.manager, self.run(task_id).id, url)

    # end 091 Task 3

    # 091 Task 5: GitHub's side of a native PR, and the watcher's pass ----------

    def _gh_row(self, pr: dict[str, Any]) -> dict[str, Any]:
        """The fake's read row of `pr`, which a live watch of the task holds
        (way 20)."""
        watch = self.watch_for(pr)
        assert watch["state"] != "stopped", f"PR #{pr['number']} is not watched"
        self._github_follows()
        rows = self.gh_state().get("pr_reads") or {}
        row = rows.get(f"{SLUG}#{pr['number']}")
        assert row is not None, f"GitHub has no PR #{pr['number']}"
        return row

    def _gh_update(self, pr: dict[str, Any], **fields: Any) -> None:
        state = self.gh_state()
        state["pr_reads"][f"{SLUG}#{pr['number']}"].update(fields)
        self.set_gh(pr_reads=state["pr_reads"])

    def _item(
        self, pr: dict[str, Any], endpoint: str, anchor: str, item: dict[str, Any]
    ) -> None:
        row = self._gh_row(pr)
        n = self.__dict__.get("_gh_item", 5000) + 1
        self.__dict__["_gh_item"] = n
        item = {"gh_id": n, "created_at": "2026-11-25T10:00:00Z", **item}
        self._gh_update(pr, **{endpoint: [*(row.get(endpoint) or []), item]})
        self.last_item_link = f"{pr['url']}#{anchor}{n}"

    def review(
        self,
        pr: dict[str, Any],
        by: str,
        state: str,
        body: str = "",
        association: str = "MEMBER",
    ) -> None:
        self._item(pr, "reviews", "pullrequestreview-", {
            "author": by, "association": association, "body": body,
            "commit_id": None, "review_state": state,
        })  # fmt: skip

    def comment(
        self, pr: dict[str, Any], by: str, body: str, association: str = "MEMBER"
    ) -> None:
        self._item(pr, "issue_comments", "issuecomment-", {
            "author": by, "association": association, "body": body,
        })  # fmt: skip

    def ci(
        self, pr: dict[str, Any], failed: list[str] | tuple[str, ...] = (),
        passed: list[str] | tuple[str, ...] = ("lint",),
    ) -> None:  # fmt: skip
        """The PR's checks now: `failed` failed, `passed` passed."""
        self._gh_row(pr)
        rows = [{"name": n, "bucket": "fail", "workflow": "ci"} for n in failed]
        rows += [{"name": n, "bucket": "pass", "workflow": "ci"} for n in passed]
        self._gh_update(pr, checks={"required": [], "all": rows, "pending": False})

    def conflict(self, pr: dict[str, Any]) -> None:
        self._gh_row(pr)
        self._gh_update(pr, mergeStateStatus="DIRTY")

    def merge(self, pr: dict[str, Any]) -> None:
        self._gh_row(pr)
        self._gh_update(pr, state="MERGED", mergedAt="2026-11-25T11:00:00Z")

    def close(self, pr: dict[str, Any]) -> None:
        self._gh_row(pr)
        self._gh_update(pr, state="CLOSED")

    def poll(self) -> list[str]:
        """One PR-watch pass over every live watch (forced, the daemon's own
        watcher), then one `native_wakes` tick; the task ids it woke. Every
        pass must succeed (way 21)."""
        from switchboard.native import wakes
        from switchboard.prwatch import poller

        self._github_follows()
        live = [
            r["id"]
            for r in self.rows("SELECT id FROM pr_watches WHERE state = 'watching'")
        ]
        for watch_id in live:
            got = self.call(
                poller.poll_one, self.core, watch_id, now=self.clock(), force=True
            )
            assert got in ("ok", "stopped"), f"the pass over {watch_id}: {got}"
        return list(self.call(wakes.deliver_due, self.manager))

    def open_pr(self, task_id: str, files: dict[str, str], branch: str) -> dict:
        self.session_commits(task_id, files, branch=branch)
        push = self.bash(task_id, f"git push -u origin {branch}")
        assert push.allowed, push.reason
        return self.session_opens_pr(task_id, head=branch)

    def session_parks(self, task_id: str, on: dict[str, Any] | None = None) -> None:
        """The session parks (on `on`'s URL, else on nothing) and ends its turn."""
        waiting = [on["url"]] if on is not None else []
        got = self.tool(task_id, "park", {"reason": "waiting", "waiting_on": waiting})
        assert got == "Parked. End your turn now.", got
        self.reply(task_id, "Parked.")

    def plan_pr_out_and_parked(self, task_id: str) -> dict[str, Any]:
        pr = self.open_pr(task_id, {"docs/superpowers/plans/p.md": "plan"}, "x-plan")
        [row] = [r for r in self.native_prs(task_id) if r.number == pr["number"]]
        assert row.role == "plan"
        self.session_parks(task_id, on=pr)
        return pr

    def impl_pr_out_and_parked(self, task_id: str) -> dict[str, Any]:
        pr = self.open_pr(task_id, {"src/fee.py": "x = 1\n"}, "x-build")
        [row] = [r for r in self.native_prs(task_id) if r.number == pr["number"]]
        assert row.role == "implementation"
        self.session_parks(task_id, on=pr)
        return pr

    def watcher_login(self, login: str) -> None:
        """From now on the daemon's gh answers `api user` as `login`, while the
        session's PRs keep the login they were opened with (fix 1: the
        session posts as the operator, the watcher may be another account).
        Call before the first pass: the poller reads its login once."""
        from switchboard.prwatch import store as prwatch_store

        assert self.call(prwatch_store.own_login, self.core.conn) == "", (
            "the watcher read its login already"
        )
        self.set_gh(login=login)

    def stop_all(self, on: bool = True) -> None:
        """crew's stop-all as RunManager reads it (`crew.stop_all_on`): a
        stand-in for the crew link at its boundary (way 24); off restores
        the world's own (none)."""
        self.manager.crew = _StopAllCrew() if on else None

    def wakes(self, task_id: str) -> list[dict]:
        return self.rows(
            "SELECT key, kind, text, delivered_at IS NOT NULL AS delivered"
            " FROM native_wakes WHERE task_id = ? ORDER BY created_at, rowid",
            task_id,
        )

    def resumed_texts(self, task_id: str) -> list[str]:
        """What reopened sessions of the task were handed (FakeRuntime.resume)."""
        mine = {r.id for r in self.runs(task_id)}
        return [p for s, p in self.fake("claude").resumed if s.run_id in mine]

    # end 091 Task 5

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
            # 091 Task 3: the PRs the session opened
            if rows := self.native_prs(task_id):
                self.record(
                    "native PRs recorded",
                    task=task_id,
                    prs=[
                        {
                            "slug": r.slug,
                            "number": r.number,
                            "url": r.url,
                            "role": r.role,
                            "draft": r.draft,
                        }
                        for r in rows
                    ],
                    watches=[
                        {
                            k: self.watch_for({"number": r.number})[k]
                            for k in ("task_id", "origin", "state")
                        }
                        for r in rows
                    ],
                )
            # end 091 Task 3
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

    # 091 Task 5: `poll` stays the Linear intake's here; the PR watcher's pass
    # (NativeWorld.poll) is `pr_poll`
    poll = ComposeLinearWorld.poll
    pr_poll = NativeWorld.poll
    # end 091 Task 5

    def native_repo(
        self,
        alias: str = "app",
        reviewers: list[str] | None = None,
        agent_setup_from: Path | None = None,  # 091 final fix I2
    ) -> None:
        if reviewers is not None:
            path = self.cfg / "repos.yaml"
            data = yaml.safe_load(path.read_text())
            [entry] = [r for r in data["repos"] if r["alias"] == alias]
            entry["reviewers"] = list(reviewers)
            path.write_text(yaml.safe_dump(data))
        super().native_repo(alias, agent_setup_from=agent_setup_from)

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
