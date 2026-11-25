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
- `native_prs`, `watch_for(pr)`, `events(task_id, kind=)`,
  `record_again(task_id, url)`.
Ways these could lie, written first:
5. the hook is asked with a spec the run never had (so the floor it shows
   is not the session's): `bash` takes the spec the fake runtime started;
6. `can_use_tool` is asked when the CLI would not (the native lane bypasses
   permissions: only the hook decides), hiding a hook that allows what it
   should not: `bash` asserts skip_permissions and asks the hook only;
7. a denied line still runs (a refused push reaching the remote): `bash`
   runs the line only on the hook's allow;
8. GitHub serves PR reads the fake never had: `_github_follows` writes each
   created PR's read row from the bare remote (its files are git's diff),
   the only thing the fake gh does not do itself.
Fix round 3 (the pre-push hook): `bash` runs a line with the session's git
environment as the runtime builds it (`worktrees.build_git_env`, then
`push_hook.pin_hooks` with the run's hooks directory), so the hook git runs
is the one a session gets; `remote_refs`, `someone_pushes`, `repo_hook`.
9. a native repo's checkout has an `origin` (the bare remote), as the
   operator's own checkout does; the daemon's own git calls never use it
   (they name the URL), and only native worlds set it;
10. a hook test that passes because git never ran the hook (the pin missing
   from the env): the refusal texts are asserted in git's own output.
"""

import contextlib
import os
import subprocess
from dataclasses import dataclass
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
        # fix round 3: the operator's checkout has its origin (way 9), set
        # before the daemon first records the repo's .git/config
        git("remote", "add", "origin", str(self.bare), cwd=self.repo_path)
        git("fetch", "-q", "origin", cwd=self.repo_path)
        # end fix round 3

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
                   for e in self.events(task_id, kind="native.pr_record_failed")),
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

    def events(self, task_id: str, kind: str | None = None) -> list[dict[str, Any]]:
        return [
            e
            for e in self.call(self.core.events_for, "task", task_id)
            if kind is None or e["kind"] == kind
        ]

    def record_again(self, task_id: str, url: str) -> Any:
        from switchboard.native import prs as native_prs

        return self.call(native_prs.record, self.manager, self.run(task_id).id, url)

    # end 091 Task 3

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
