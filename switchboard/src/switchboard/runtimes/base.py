from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol


@dataclass(frozen=True)
class RunSpec:
    run_id: str
    cwd: Path
    config_dir: Path
    model: str
    session_id: str | None
    auto_allow_commands: tuple[str, ...]
    git_dir: Path | None = None  # the repo's .git: writable by sandboxed commits


class RuntimeCallbacks(Protocol):
    async def activity(self, run_id: str) -> None:
        """The session produced something (any stream message): not stalled."""
        ...

    async def session_started(self, run_id: str, session_id: str) -> None: ...
    async def message(self, run_id: str, text: str) -> None: ...
    async def tool_use(
        self, run_id: str, tool: str, tool_input: dict[str, Any]
    ) -> None:
        """The agent called a tool (before any permission decision)."""
        ...

    async def question(
        self, run_id: str, kind: str, body: dict[str, Any]
    ) -> dict[str, Any]: ...
    async def turn_finished(self, run_id: str, summary: str) -> None: ...
    async def failed(self, run_id: str, error_kind: str, detail: str) -> None: ...


class WorkerRuntime(Protocol):
    async def start(self, spec: RunSpec, prompt: str) -> None: ...
    async def resume(self, spec: RunSpec, prompt: str) -> None: ...
    async def send(
        self, run_id: str, text: str, mode: Literal["queue", "interrupt"]
    ) -> None: ...
    async def interrupt(self, run_id: str) -> None: ...
    async def close(self, run_id: str) -> None: ...
    def has_session(self, run_id: str) -> bool: ...
