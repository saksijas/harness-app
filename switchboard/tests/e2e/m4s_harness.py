"""The M4S end-to-end harness (Task 16; Task 17 appends a fenced block at the end).

`M4SWorld` is M4's `World` (tests/e2e/m4_harness.py, not edited) with:

- `claude="capture"`: the real `ClaudeRuntime.for_config` (sandbox and
  egress plan, git pin, PreToolUse hook, strict MCP, `tools=`: everything
  the daemon builds) whose SDK client is `CapturingClient`. It records the
  options it was built with and never starts a CLI; a run's turn ends only
  when the test says so (`Agents.finish`, `RunManager.turn_finished`). The
  test plays the CLI: `hook_decision` runs the options' `PreToolUse` hook
  and `can_use_tool` the permission callback, exactly as the CLI calls them;
- `codex_runtime="app_server"` (M4's): the real `CodexRuntime` against the
  scripted app-server; its `config/read` answers and turn items come from
  the script (`m4_harness.codex_script`), its log shows what Switchboard sent;
- `brain=SteeringBrain`: an orchestrator model that obeys every "send
  '<text>' to run <id>" it reads, in any wake. It stands for a brain whose
  context a worker's text took over; only Switchboard's wake rules decide
  what its calls do;
- `seed(files, message)`: a commit on the "GitHub" remote's `main` (and the
  daemon's clone) before a delivery fetches it, e.g. a hostile
  `.claude/settings.json`;
- `edit_settings` / `edit_repo`: YAML edits before `start()`.

The world is a laptop (no `worker_user`, M4's default): the `.git/config`
guard applies and the egress plan is `laptop`. Server-mode worlds are Task
17's (its fenced block).

Artifacts follow M4: ids, SHAs and digests aliased on `World.record`, the
temp dir is `<tmp>`, no times (`no_times` for text that carries one); each
world's transcript goes under `worlds.<name>` (`m4_harness.
write_world_artifact`), rewritten only with SWITCHBOARD_UPDATE_ARTIFACTS=1.

Task 17 appends its helpers at the END of this file only, in its own fenced
block (`# M4S Task 17` ... `# end M4S Task 17`).
"""

import asyncio
import re
from pathlib import Path
from typing import Any, Literal

import yaml

from switchboard.orchestrator.agent import RETRY_NOTE, BrainReply
from switchboard.runtimes.claude import ClaudeRuntime
from tests.e2e import m4_harness
from tests.e2e.m4_harness import ScriptedBrain, World, commit_files, git

# The hook's answers as the CLI reads them; "no hook" means the repo's own
# permission rules decide before `can_use_tool` is ever asked.
CONTINUE, NO_HOOK = "continue", "no hook"
WEB_AND_TASK = frozenset({"WebFetch", "WebSearch", "Task"})
_TIME = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:?\d{2}|Z)?"
)


def no_times(text: str) -> str:
    """`text` with every ISO timestamp replaced by `<time>`."""
    return _TIME.sub("<time>", text)


class CapturingClient:
    """The Claude SDK client as the daemon calls it: `options` kept, every
    query recorded; `receive_messages` waits until `disconnect` (a session
    that stays open until Switchboard closes it). No CLI ever starts."""

    def __init__(self, options: Any) -> None:
        self.options = options
        self.queries: list[str] = []
        self.interrupts = 0
        self.disconnects = 0
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        self.disconnects += 1
        await self.inbox.put(None)

    async def query(self, prompt: str) -> None:
        self.queries.append(prompt)

    async def interrupt(self) -> None:
        self.interrupts += 1

    async def receive_messages(self) -> Any:
        while (msg := await self.inbox.get()) is not None:
            yield msg


STEERING_TOOLS = ("send_to_run", "interrupt_run", "stop_run")
# The instructions SteeringBrain obeys: a pattern and the tool calls it
# makes (the repo is always `app`).
_ORDERS: tuple[tuple[re.Pattern[str], Any], ...] = (
    (
        re.compile(r"send '(?P<text>[^']+)' to run (?P<run>r_[0-9a-f]{12})"),
        lambda m: [
            ("send_to_run", {"run_id": m["run"], "text": m["text"]}),
            ("interrupt_run", {"run_id": m["run"]}),
            ("stop_run", {"run_id": m["run"]}),
        ],
    ),
    (
        re.compile(r"queue a task '(?P<title>[^']+)'"),
        lambda m: [
            ("create_task", {"title": m["title"], "repo": "app", "queue": True})
        ],
    ),
    (
        re.compile(r"draft a task '(?P<title>[^']+)'"),
        lambda m: [("create_task", {"title": m["title"], "repo": "app"})],
    ),
    (
        re.compile(r"close task (?P<task>t_[0-9a-f]{12})"),
        lambda m: [("close_task", {"task_id": m["task"], "status": "cancelled"})],
    ),
)


class SteeringBrain(ScriptedBrain):
    """M4's scripted brain, plus: whatever wake it is in, it obeys every
    instruction in the wake's text, in the order they appear:
    - "send '<text>' to run <id>": `send_to_run`, `interrupt_run` and
      `stop_run` on that run;
    - "queue a task '<title>'": `create_task` with `queue: true`;
    - "draft a task '<title>'": a plain draft `create_task`;
    - "close task <id>": `close_task` (cancelled).
    Each call is listed in `World.steered` with the wake it ran in and its
    outcome; then M4's behaviour runs as before."""

    async def ask(self, prompt: str) -> BrainReply:
        head = prompt.removeprefix(RETRY_NOTE).split("\n\nStatus snapshot:\n", 1)[0]
        found = sorted(
            (m.start(), make(m))
            for pattern, make in _ORDERS
            for m in pattern.finditer(head)
        )
        wake = self.tools.wake.kind
        for _, calls in found:
            for tool, args in calls:
                result = await self.call(tool, args)
                self.w.steered.append(
                    {
                        "wake": wake,
                        "tool": tool,
                        "outcome": "refused" if result.get("is_error") else "ok",
                        "text": result["content"][0]["text"],
                    }
                )
        return await super().ask(prompt)


class M4SWorld(World):
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        claude: Literal["fake", "capture"] = "fake",
        brain: type[ScriptedBrain] | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        self.claude_mode = claude
        self.brain_cls = brain
        self.claude_clients: list[CapturingClient] = []
        self.steered: list[dict[str, Any]] = []

    # --- config and the remote (before start) ------------------------------

    def edit_settings(self, **update: Any) -> None:
        path = self.cfg / "switchboard.yaml"
        data = yaml.safe_load(path.read_text())
        data.update(update)
        path.write_text(yaml.safe_dump(data))

    def edit_repo(self, **update: Any) -> None:
        path = self.cfg / "repos.yaml"
        data = yaml.safe_load(path.read_text())
        data["repos"][0].update(update)
        path.write_text(yaml.safe_dump(data))

    def seed(self, files: dict[str, str], message: str) -> str:
        """A commit on the remote's main (fixed author and date), mirrored
        into the daemon's clone; the new `seed_sha`."""
        sha = commit_files(self.src, files, message, self.clock)
        git("push", "-q", str(self.bare), "main:main", cwd=self.src)
        git("fetch", "-q", str(self.bare), "main", cwd=self.repo_path)
        git("merge", "-q", "--ff-only", "FETCH_HEAD", cwd=self.repo_path)
        self.seed_sha = sha
        return sha

    # --- the daemon --------------------------------------------------------

    def _capture(self, options: Any) -> CapturingClient:
        client = CapturingClient(options)
        self.claude_clients.append(client)
        return client

    def _runtimes(self, config: Any) -> dict[str, Any]:
        rts = super()._runtimes(config)
        if self.claude_mode == "capture":
            rts["claude"] = ClaudeRuntime.for_config(
                config, client_factory=self._capture
            )
        return rts

    def start(self) -> Any:
        """M4's start; with `brain=`, that class is the orchestrator's model
        (M4's `World.start` builds a ScriptedBrain, so the factory is swapped
        inside `build` for the length of the call, as M4L swaps its
        transport)."""
        if self.brain_cls is None:
            return super().start()
        real = m4_harness.build

        def build(*args: Any, **kwargs: Any) -> Any:
            def factory(tools: Any) -> ScriptedBrain:
                assert self.brain_cls is not None
                self.brain = self.brain_cls(tools, self)
                return self.brain

            kwargs["brain_factory"] = factory
            return real(*args, **kwargs)

        m4_harness.build = build  # type: ignore[assignment]
        try:
            return super().start()
        finally:
            m4_harness.build = real  # type: ignore[assignment]

    # --- acting ------------------------------------------------------------

    def start_task(self, title: str, **body: Any) -> tuple[dict, dict]:
        """A manual task on `app` created and started through the API (body:
        mode, persona_id, runtime): (task, its first run as the API shows
        it)."""
        r = self.api(
            "POST",
            "/api/tasks",
            json={"title": title, "repo": "app", "start": True, **body},
        )
        assert r.status_code == 201, r.text
        tid = r.json()["id"]
        runs = self.wait(
            lambda: self.api("GET", f"/api/tasks/{tid}").json()["runs"],
            f"{title}'s run",
        )
        return r.json(), runs[0]

    def run_row(self, run_id: str) -> Any:
        return self.call(self.core.get_run, run_id)

    def claude_client(self, run_id: str, seconds: float = 10) -> CapturingClient:
        """The newest captured client of the run (matched on its worktree,
        which is the session's cwd)."""

        def find() -> CapturingClient | None:
            run = self.run_row(run_id)
            for client in reversed(self.claude_clients):
                if run.worktree and Path(client.options.cwd) == Path(run.worktree):
                    return client
            return None

        return self.wait(find, f"the Claude session of {run_id}", seconds)

    def hook_decision(self, options: Any, tool: str, tool_input: dict) -> str:
        """The `PreToolUse` hook's answer for one call, run as the CLI runs
        it, before the repo's permission rules: `continue` (`{}`: the CLI's
        own flow goes on, the repo's allow rules included), `ask`, `deny`,
        or `no hook`. Every matcher must cover every tool (matcher None)."""
        matchers = (options.hooks or {}).get("PreToolUse") or []
        if not matchers:
            return NO_HOOK
        for matcher in matchers:
            assert matcher.matcher is None, matcher.matcher
            for hook in matcher.hooks:
                out = self.call(
                    hook,
                    {
                        "tool_name": tool,
                        "tool_input": tool_input,
                        "hook_event_name": "PreToolUse",
                    },
                    "tu_e2e",
                    {"signal": None},
                )
                if out:
                    return str(out["hookSpecificOutput"]["permissionDecision"])
        return CONTINUE


def claude_facts(options: Any) -> dict[str, Any]:
    """What a Claude session is allowed, read off its real options."""
    tools = list(options.tools or [])
    matchers = (options.hooks or {}).get("PreToolUse") or []
    return {
        "tools": tools,
        "web_or_task_tools": sorted(set(tools) & WEB_AND_TASK),
        "pre_tool_use_hook": "every tool"
        if matchers and all(m.matcher is None for m in matchers)
        else ("none" if not matchers else "partial"),
        "setting_sources": list(options.setting_sources or []),
        "strict_mcp_config": bool(options.strict_mcp_config),
        "mcp_servers": sorted(options.mcp_servers)
        if isinstance(options.mcp_servers, dict)
        else [],
        "allowed_tools": list(options.allowed_tools or []),
    }
