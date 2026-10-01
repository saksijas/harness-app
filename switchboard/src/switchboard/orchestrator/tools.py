"""The orchestrator's closed tool list: thin calls into RunManager and Core.

There is deliberately no tool that answers a question: permission, approval,
decision and failure questions go from core to the user only.

Every tool returns a result and never raises (`_guarded`): a missing argument,
a wrong type, an unknown id or a closed run comes back as an `is_error` result
the model can read, instead of a protocol error it would retry blindly.
"""

import functools
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from claude_agent_sdk import McpSdkServerConfig, create_sdk_mcp_server, tool

from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import NotFound
from switchboard.core.snapshot import status_snapshot
from switchboard.core.worktrees import WorktreeError
from switchboard.orchestrator.policy import MCP_PREFIX, SERVER_NAME, TOOL_NAMES

log = logging.getLogger(__name__)

ToolResult = dict[str, Any]
SendToUser = Callable[[str], Awaitable[None]]
Handler = Callable[["OrchestratorTools", dict[str, Any]], Awaitable[ToolResult]]
CLOSED_RUN_STATUSES = ("done", "stopped")
M2_RUNTIME = "claude"  # no Codex runtime in M2


class ToolInputError(ValueError):
    """A tool argument is missing or malformed; the message is shown verbatim."""


def _ok(data: Any) -> ToolResult:
    text = data if isinstance(data, str) else json.dumps(data, sort_keys=True)
    return {"content": [{"type": "text", "text": text}]}


def _error(message: str) -> ToolResult:
    return {"content": [{"type": "text", "text": message}], "is_error": True}


def _str_arg(args: dict[str, Any], key: str, default: str | None = None) -> str:
    value = args.get(key, default)
    if value is None:
        raise ToolInputError(f"missing argument {key!r}")
    if not isinstance(value, str):
        raise ToolInputError(f"{key} must be a string")
    return value


def _bool_arg(args: dict[str, Any], key: str) -> bool:
    value = args.get(key, False)
    if not isinstance(value, bool):
        raise ToolInputError(f"{key} must be true or false")
    return value


def _guarded(method: Handler) -> Handler:
    """Turn every exception from a tool into an error result (ruling PF6)."""

    @functools.wraps(method)
    async def wrapper(self: "OrchestratorTools", args: dict[str, Any]) -> ToolResult:
        if not isinstance(args, dict):
            return _error("arguments must be an object")
        try:
            return await method(self, args)
        except ToolInputError as exc:
            return _error(str(exc))
        except NotFound as exc:
            return _error(f"not found: {exc}")
        except RunClosed as exc:
            return _error(f"run {exc} is closed")
        except Exception as exc:
            log.exception("orchestrator tool %s failed", method.__name__)
            return _error(f"{method.__name__} failed: {type(exc).__name__}: {exc}")

    return wrapper


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


_STR = {"type": "string"}

TOOL_SPECS: list[tuple[str, str, dict[str, Any]]] = [
    (
        "status",
        "Snapshot of the queue, drafts, runs and pending questions.",
        _schema({}, []),
    ),
    (
        "create_task",
        "Create a task in a configured repo (alias). It stays a draft unless "
        "queue or start is true; start runs it now if capacity allows.",
        _schema(
            {
                "title": _STR,
                "body": _STR,
                "repo": _STR,
                "runtime": {"type": "string", "enum": [M2_RUNTIME]},
                "queue": {"type": "boolean"},
                "start": {"type": "boolean"},
            },
            ["title", "body", "repo"],
        ),
    ),
    (
        "reorder_queue",
        "Put these queued task ids first, in this order; the rest keep their order.",
        _schema({"task_ids": {"type": "array", "items": _STR}}, ["task_ids"]),
    ),
    (
        "start_run",
        "Start a draft or queued task now if capacity allows, else queue it.",
        _schema({"task_id": _STR}, ["task_id"]),
    ),
    (
        "send_to_run",
        "Send a follow-up or steering message to a run. mode=interrupt stops "
        "its current turn first.",
        _schema(
            {
                "run_id": _STR,
                "text": _STR,
                "mode": {"type": "string", "enum": ["queue", "interrupt"]},
            },
            ["run_id", "text"],
        ),
    ),
    (
        "interrupt_run",
        "Stop a running run's current turn; the session stays open.",
        _schema({"run_id": _STR}, ["run_id"]),
    ),
    ("stop_run", "End a run for good.", _schema({"run_id": _STR}, ["run_id"])),
    (
        "close_task",
        "Close a task as done or cancelled: stops its runs, releases its worktree.",
        _schema(
            {
                "task_id": _STR,
                "status": {"type": "string", "enum": ["done", "cancelled"]},
            },
            ["task_id", "status"],
        ),
    ),
    (
        "reply_to_user",
        "Send a short plain-text message to the user's phone. The only way the "
        "user sees anything you say.",
        _schema({"text": _STR}, ["text"]),
    ),
]
if tuple(name for name, _, _ in TOOL_SPECS) != TOOL_NAMES:  # pragma: no cover
    raise RuntimeError("TOOL_SPECS and policy.TOOL_NAMES disagree")


class OrchestratorTools:
    def __init__(self, manager: RunManager, send_to_user: SendToUser) -> None:
        self.manager = manager
        self.core = manager.core
        self.send_to_user = send_to_user

    @_guarded
    async def status(self, args: dict[str, Any]) -> ToolResult:
        return _ok(status_snapshot(self.core))

    @_guarded
    async def create_task(self, args: dict[str, Any]) -> ToolResult:
        title = _str_arg(args, "title").strip()
        if not title:
            raise ToolInputError("title is empty")
        body = _str_arg(args, "body", "")
        repo = _str_arg(args, "repo")
        runtime = _str_arg(args, "runtime", M2_RUNTIME)
        queue, start = _bool_arg(args, "queue"), _bool_arg(args, "start")
        if runtime != M2_RUNTIME:
            return _error(f"only the {M2_RUNTIME} runtime is available")
        try:
            self.manager.config.repo(repo)
        except KeyError:
            known = ", ".join(r.alias for r in self.manager.config.repos)
            return _error(f"unknown repo {repo!r}; configured repos: {known}")
        if reason := self.manager.unavailable_reason(runtime):
            return _error(reason)
        task = self.core.create_task(
            title, repo, body=body, runtime=runtime, queued=queue and not start
        )
        if not start:
            return _ok({"task_id": task.id, "status": task.status})
        return await self._start(task.id)

    async def _start(self, task_id: str) -> ToolResult:
        try:
            run = await self.manager.start_task(task_id)
        except WorktreeError as exc:
            return _error(f"task {task_id} could not start: {exc}")
        status = self.core.get_task(task_id).status
        if run is None:
            return _ok(
                {
                    "task_id": task_id,
                    "status": status,
                    "note": "no free capacity; it starts when a slot frees",
                }
            )
        return _ok(
            {
                "task_id": task_id,
                "status": status,
                "run_id": run.id,
                "run_status": run.status,
            }
        )

    @_guarded
    async def reorder_queue(self, args: dict[str, Any]) -> ToolResult:
        task_ids = args.get("task_ids")
        if not isinstance(task_ids, list) or not all(
            isinstance(t, str) for t in task_ids
        ):
            raise ToolInputError("task_ids must be a list of task id strings")
        try:
            self.core.reorder_queue(task_ids)
        except NotFound as exc:
            return _error(f"no task {exc}")
        except ValueError as exc:
            return _error(str(exc))
        return _ok({"queue": status_snapshot(self.core)["queue"]})

    @_guarded
    async def start_run(self, args: dict[str, Any]) -> ToolResult:
        task_id = _str_arg(args, "task_id")
        try:
            task = self.core.get_task(task_id)
        except NotFound:
            return _error(f"no task {task_id}")
        if task.status in ("done", "cancelled"):
            return _error(f"task {task_id} is {task.status}")
        if task.default_runtime != M2_RUNTIME:
            return _error(
                f"task {task_id} uses runtime {task.default_runtime!r}; "
                f"only {M2_RUNTIME} runs can start"
            )
        for run in self.core.list_runs(task_id=task_id):
            if run.status == "idle":
                return _error(
                    f"task {task_id} has idle run {run.id}; "
                    "use send_to_run to follow up"
                )
            if run.status not in CLOSED_RUN_STATUSES:
                return _error(f"task {task_id} already has run {run.id} ({run.status})")
        if reason := self.manager.unavailable_reason(task.default_runtime):
            return _error(reason)
        return await self._start(task_id)

    @_guarded
    async def send_to_run(self, args: dict[str, Any]) -> ToolResult:
        run_id = _str_arg(args, "run_id")
        text = _str_arg(args, "text").strip()
        mode = _str_arg(args, "mode", "queue")
        if not text:
            raise ToolInputError("text is empty")
        if mode not in ("queue", "interrupt"):
            raise ToolInputError("mode must be queue or interrupt")
        try:
            await self.manager.send(run_id, text, mode, source="orchestrator")
        except NotFound:
            return _error(f"no run {run_id}")
        except RunClosed:
            return _error(f"run {run_id} is closed")
        return _ok({"run_id": run_id, "status": self.core.get_run(run_id).status})

    @_guarded
    async def interrupt_run(self, args: dict[str, Any]) -> ToolResult:
        run_id = _str_arg(args, "run_id")
        try:
            await self.manager.interrupt(run_id)
        except NotFound:
            return _error(f"no run {run_id}")
        except RunClosed:
            return _error(f"run {run_id} is not running")
        return _ok({"run_id": run_id, "interrupted": True})

    @_guarded
    async def stop_run(self, args: dict[str, Any]) -> ToolResult:
        run_id = _str_arg(args, "run_id")
        try:
            run = await self.manager.stop(run_id)
        except NotFound:
            return _error(f"no run {run_id}")
        return _ok({"run_id": run.id, "status": run.status})

    @_guarded
    async def close_task(self, args: dict[str, Any]) -> ToolResult:
        task_id = _str_arg(args, "task_id")
        status = _str_arg(args, "status")
        if status not in ("done", "cancelled"):
            raise ToolInputError("status must be done or cancelled")
        try:
            task = await self.manager.close_task(task_id, status)
        except NotFound:
            return _error(f"no task {task_id}")
        except WorktreeError as exc:
            return _error(f"task {task_id} could not release its worktree: {exc}")
        return _ok({"task_id": task.id, "status": task.status})

    @_guarded
    async def reply_to_user(self, args: dict[str, Any]) -> ToolResult:
        text = _str_arg(args, "text").strip()
        if not text:
            raise ToolInputError("text is empty")
        await self.send_to_user(text)
        return _ok("sent")


def build_server(tools: OrchestratorTools) -> McpSdkServerConfig:
    return create_sdk_mcp_server(
        SERVER_NAME,
        tools=[
            tool(name, description, schema)(getattr(tools, name))
            for name, description, schema in TOOL_SPECS
        ],
    )


def allowed_tool_names() -> list[str]:
    return [f"{MCP_PREFIX}{name}" for name, _, _ in TOOL_SPECS]
