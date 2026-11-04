import asyncio
from typing import Any, Literal

from switchboard.runtimes import worker_tools  # Pair Task 6
from switchboard.runtimes.base import (  # M4R Task 1: UsageSample
    ContextUse,  # 030
    RunSpec,
    RuntimeCallbacks,
    UsageSample,
)

TOOL_RESULT_EVENT = "run.runtime.tool_result"  # P2e Task 8 fix round 1


class FakeRuntime:
    def __init__(self) -> None:
        self.callbacks: RuntimeCallbacks | None = None
        self.started: list[tuple[RunSpec, str]] = []
        self.resumed: list[tuple[RunSpec, str]] = []
        self.sent: list[tuple[str, str, str]] = []
        self.closed: list[str] = []
        self.interrupted: list[str] = []
        self._live: set[str] = set()
        # M4R Task 1: the pid session_pid reports per live run (tests set
        # it); the names of the tools open per run, by tool id.
        self.pids: dict[str, int] = {}
        self._open_tools: dict[str, dict[str, str]] = {}
        # end M4R Task 1

    async def start(self, spec: RunSpec, prompt: str) -> None:
        self.started.append((spec, prompt))
        self._live.add(spec.run_id)
        assert self.callbacks
        await self.callbacks.session_started(spec.run_id, f"sess-{spec.run_id}")

    async def resume(self, spec: RunSpec, prompt: str) -> None:
        self.resumed.append((spec, prompt))
        self._live.add(spec.run_id)

    async def send(
        self, run_id: str, text: str, mode: Literal["queue", "interrupt"]
    ) -> None:
        self.sent.append((run_id, text, mode))

    async def interrupt(self, run_id: str) -> None:
        self.interrupted.append(run_id)

    async def close(self, run_id: str) -> None:
        self.closed.append(run_id)
        self._live.discard(run_id)

    def has_session(self, run_id: str) -> bool:
        return run_id in self._live

    def ask(self, run_id: str, kind: str, body: dict[str, Any]) -> asyncio.Task:
        assert self.callbacks
        return asyncio.create_task(self.callbacks.question(run_id, kind, body))

    async def say(self, run_id: str, text: str) -> None:
        """The agent writes text (as the Claude runtime reports it)."""
        assert self.callbacks
        await self.callbacks.activity(run_id)
        await self.callbacks.message(run_id, text)

    async def use_tool(
        self,
        run_id: str,
        tool: str,
        tool_input: dict[str, Any],
        tool_id: str | None = None,
    ) -> None:
        """The agent calls a tool (as the Claude runtime reports it)."""
        assert self.callbacks
        await self.callbacks.activity(run_id)
        await self.callbacks.tool_use(run_id, tool, tool_input, tool_id=tool_id)

    # M4R Task 1: the signals Tasks 2 and 3 make the real runtimes report
    # (M4R spec §2.3), in the Claude runtime's order.
    def session_pid(self, run_id: str) -> int | None:
        return self.pids.get(run_id) if run_id in self._live else None

    async def open_tool(
        self, run_id: str, tool_id: str, name: str, tool_input: dict[str, Any]
    ) -> None:
        """A tool starts: the existing `tool_use`, then `tool_state` open."""
        assert self.callbacks
        self._open_tools.setdefault(run_id, {})[tool_id] = name
        await self.callbacks.activity(run_id)
        await self.callbacks.tool_use(run_id, name, tool_input, tool_id=tool_id)
        await self.callbacks.tool_state(run_id, tool_id, "open", name)

    async def close_tool(
        self,
        run_id: str,
        tool_id: str,
        is_error: bool | None = None,
        content: Any = None,  # workspace Task 1
    ) -> None:
        """The tool's result arrives; an id never opened closes as "unknown"."""
        assert self.callbacks
        name = self._open_tools.get(run_id, {}).pop(tool_id, "unknown")
        await self.callbacks.activity(run_id)
        # P2e Task 8 fix round 1: the result, as the real runtimes record it
        if is_error is not None:  # a result the test names; none otherwise
            await self.callbacks.record_runtime_event(
                run_id, TOOL_RESULT_EVENT, {"tool_id": tool_id, "is_error": is_error}
            )
        # workspace Task 1: its content, scripted, for the transcript
        if content is not None:
            await self.callbacks.tool_result(run_id, tool_id, content, bool(is_error))
        # end workspace Task 1
        await self.callbacks.tool_state(run_id, tool_id, "closed", name)

    async def report_usage(self, run_id: str, sample: UsageSample) -> None:
        """A usage message (Claude ResultMessage, Codex tokenUsage)."""
        assert self.callbacks
        await self.callbacks.activity(run_id)
        await self.callbacks.usage(run_id, sample)

    # 030
    async def report_context(
        self, run_id: str, used_tokens: int, window_tokens: int
    ) -> None:
        """A model call's context use (Claude AssistantMessage usage, Codex
        tokenUsage `last`)."""
        assert self.callbacks
        await self.callbacks.activity(run_id)
        await self.callbacks.context_use(run_id, ContextUse(used_tokens, window_tokens))

    # end 030

    # Pair Task 6: a pair tool call as the real runtimes make it: the same
    # checks (`worker_tools.pair_body`), then Core's answer.
    async def call_pair_tool(self, run_id: str, name: str, args: Any) -> str:
        assert self.callbacks
        role = next(
            (
                s.pair_role
                for s, _ in reversed([*self.started, *self.resumed])
                if s.run_id == run_id and s.pair_role
            ),
            None,
        )
        if role is None:
            return f"invalid {name} call: this run has no pair role"
        try:
            body = worker_tools.pair_body(name, role, args)
        except ValueError as exc:
            return f"invalid {name} call: {exc}"
        await self.callbacks.activity(run_id)
        return await self.callbacks.pair_tool(run_id, name, body)

    # end Pair Task 6

    def die(self, run_id: str) -> None:
        """The session disappears with no result: no callback, no close."""
        self._live.discard(run_id)
        self._open_tools.pop(run_id, None)

    # end M4R Task 1
