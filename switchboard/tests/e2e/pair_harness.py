"""The Pair end-to-end harness. Each Pair task adds its helpers in its own
fenced block (`# Pair Task <n>` ... `# end Pair Task <n>`)."""

# Pair Task 7
import asyncio
import dataclasses
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from claude_agent_sdk import SystemMessage, ToolPermissionContext

from switchboard.core import workspace_env
from switchboard.core.runs import RunManager
from switchboard.runtimes.pair_context import PairContext
from tests.e2e.m4_harness import git
from tests.e2e.m4s_harness import M4SWorld

CTX = ToolPermissionContext(tool_use_id="tu_pair")
# The hand-built pair context (the Pair kind arrives in Task 9): the guard's
# task id and slug are the brief's literal ones, so the hostile table reads
# exactly as written (`sb/t_x-...`, `o/r`).
PAIR_TASK_ID, PAIR_SLUG, PAIR_PR = "t_x", "o/r", 5
TARGET_REF = "refs/switchboard/target/main"


class PairGuardWorld(M4SWorld):
    """A laptop capture world (M4SWorld, `claude="capture"`): the real
    ClaudeRuntime with its real permission callback and PreToolUse hook,
    the real RunManager behind it (`pair_push_scan` included). A task
    whose title is in `pair_titles` gets its run's RunSpec as Task 9 will
    build it: `pair_role="author"` and a PairContext."""

    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        super().__init__(tmp_path, monkeypatch, claude="capture", **kw)
        self.pair_titles: set[str] = set()
        world = self
        real = RunManager._spec

        def _spec(mgr: RunManager, run: Any, *, resuming: bool = False) -> Any:
            spec = real(mgr, run, resuming=resuming)
            task = mgr.core.get_task(run.task_id)
            if task.title not in world.pair_titles:
                return spec
            repo = mgr.config.repo(task.repo)
            ctx = PairContext(
                task_id=PAIR_TASK_ID,
                repo_slug=PAIR_SLUG,
                default_branch=repo.default_branch,
                pr_number=PAIR_PR,
                cwd=spec.cwd,
                scratch=(),
            )
            return dataclasses.replace(spec, pair_role="author", pair=ctx)

        monkeypatch.setattr(RunManager, "_spec", _spec)

    def start_pair_author(self, title: str) -> dict:
        """A manual build task on Claude whose run is a Pair author. Core's
        scan base, refs/switchboard/target/main, is what Task 9's
        `gitops.fetch_target` writes when it makes the Pair worktree; here the
        remote's main (the seed) stands in for the fetch."""
        git("update-ref", TARGET_REF, "main", cwd=self.repo_path)
        self.pair_titles.add(title)
        _, run = self.start_task(title, mode="code", runtime="claude")
        return run

    def can_use_tool(self, run_id: str, tool: str, tool_input: dict) -> Any:
        """The run's real `can_use_tool`, called as the CLI calls it. A call
        that would ask the operator comes back as `behavior == "ask"` (the
        question is answered no so the call ends)."""
        options = self.claude_client(run_id).options

        async def begin() -> tuple[asyncio.Task, str | None]:
            task = asyncio.create_task(options.can_use_tool(tool, tool_input, CTX))
            for _ in range(1000):
                if task.done():
                    return task, None
                if q := self.core.pending_question_for(run_id):
                    return task, q.id
                await asyncio.sleep(0.005)
            raise AssertionError(f"{tool} neither answered nor asked")

        task, qid = self.call(begin)

        async def result() -> Any:
            return await task

        if qid is None:
            return self.call(result)
        r = self.api(
            "POST", f"/api/questions/{qid}/answer", json={"answer": {"allow": False}}
        )
        assert r.status_code == 200, r.text
        self.call(result)
        return SimpleNamespace(behavior="ask", message="asked the operator")

    def hook(self, run_id: str, tool: str, tool_input: dict) -> str:
        return self.hook_decision(self.claude_client(run_id).options, tool, tool_input)

    def session_init(self, run_id: str, session_id: str) -> None:
        """The CLI's `init` message: the runtime and Core learn the id."""
        client = self.claude_client(run_id)
        msg = SystemMessage(subtype="init", data={"session_id": session_id})
        self.call(client.inbox.put, msg)
        self.wait(
            lambda: self.run_row(run_id).session_id == session_id,
            f"session {session_id} recorded",
        )

    def account_dir(self, run_id: str) -> Path:
        alias = self.run_row(run_id).account
        return next(a.config_dir for a in self.config.accounts if a.alias == alias)

    def tool_results_file(self, run_id: str, session_id: str) -> Path:
        """Where the Claude CLI writes a large tool result of this session
        (`<config_dir>/projects/<encoded cwd>/<session>/tool-results/`)."""
        cwd = Path(self.run_row(run_id).worktree)
        path = (
            self.account_dir(run_id)
            / "projects"
            / workspace_env.claude_project_key(cwd)
            / session_id
            / "tool-results"
            / "r1.txt"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("a long tool result\n")
        return path

    def scratchpad(self, run_id: str, session_id: str) -> Path:
        """The session's scratchpad under the CLI's temp root."""
        cwd = Path(self.run_row(run_id).worktree)
        return (
            workspace_env.claude_tmp_root()
            / f"claude-{os.getuid()}"
            / workspace_env.claude_project_key(cwd)
            / session_id
            / "scratchpad"
        )


# end Pair Task 7
