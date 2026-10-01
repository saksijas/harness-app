import asyncio
from typing import Any, Literal

from switchboard.runtimes.base import RunSpec, RuntimeCallbacks


class FakeRuntime:
    def __init__(self) -> None:
        self.callbacks: RuntimeCallbacks | None = None
        self.started: list[tuple[RunSpec, str]] = []
        self.resumed: list[tuple[RunSpec, str]] = []
        self.sent: list[tuple[str, str, str]] = []
        self.closed: list[str] = []
        self.interrupted: list[str] = []
        self._live: set[str] = set()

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
        self, run_id: str, tool: str, tool_input: dict[str, Any]
    ) -> None:
        """The agent calls a tool (as the Claude runtime reports it)."""
        assert self.callbacks
        await self.callbacks.activity(run_id)
        await self.callbacks.tool_use(run_id, tool, tool_input)
