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

from switchboard.activity import summarize_args
from switchboard.core import capacity, persona_resolve, persona_store
from switchboard.core.models import Task
from switchboard.core.persona_resolve import PersonaMismatch, choose_for_new_task
from switchboard.core.personas import MODES
from switchboard.core.runs import (
    RunClosed,
    RunManager,
    RuntimeUnavailable,
    WorkspaceBusy,
)
from switchboard.core.service import NotFound, TaskClosedError  # M4 Task 11b fixes
from switchboard.core.snapshot import status_snapshot
from switchboard.core.worktrees import WorktreeError
from switchboard.orchestrator.policy import MCP_PREFIX, SERVER_NAME, TOOL_NAMES
from switchboard.orchestrator.prompt import repos_entry  # M3c Task 10

log = logging.getLogger(__name__)

ToolResult = dict[str, Any]
SendToUser = Callable[[str], Awaitable[None]]
Handler = Callable[["OrchestratorTools", dict[str, Any]], Awaitable[ToolResult]]
CLOSED_RUN_STATUSES = ("done", "stopped")
M2_RUNTIME = "claude"  # UNUSED since M3b: the runtime follows the persona
RUNTIMES = ("claude", "codex")
TITLE_MAX = 200
PERSONA_NAME_MAX = 60
MODE_MAX = 32  # the longest mode is 12 characters
PERSONA_LIST_MAX = 20  # names listed in an unknown-persona error
TEXT_MAX = 32000  # task body, follow-ups, replies to the user
# A run in these states is blocked on a question only the user may answer.
USER_ONLY_RUN_STATUSES = ("failed", "waiting")


class ToolInputError(ValueError):
    """A tool argument is missing or malformed; the message is shown verbatim."""


def _ok(data: Any) -> ToolResult:
    text = data if isinstance(data, str) else json.dumps(data, sort_keys=True)
    return {"content": [{"type": "text", "text": text}]}


def _error(message: str) -> ToolResult:
    return {"content": [{"type": "text", "text": message}], "is_error": True}


def _merge_payload(result: ToolResult, extra: dict[str, Any]) -> ToolResult:
    """Add `extra` to a successful JSON result; an error passes through."""
    if result.get("is_error"):
        return result
    return _ok({**json.loads(result["content"][0]["text"]), **extra})


def _str_arg(
    args: dict[str, Any],
    key: str,
    default: str | None = None,
    *,
    max_length: int | None = None,
) -> str:
    value = args.get(key, default)
    if value is None:
        raise ToolInputError(f"missing argument {key!r}")
    if not isinstance(value, str):
        raise ToolInputError(f"{key} must be a string")
    if max_length is not None and len(value) > max_length:
        raise ToolInputError(f"{key} is longer than {max_length} characters")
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
        result = await _run(method, self, args)
        self.record_tool(method.__name__, args, not result.get("is_error", False))
        return result

    return wrapper


async def _run(
    method: Handler, tools: "OrchestratorTools", args: dict[str, Any]
) -> ToolResult:
    if not isinstance(args, dict):
        return _error("arguments must be an object")
    try:
        return await method(tools, args)
    except ToolInputError as exc:
        return _error(str(exc))
    except NotFound as exc:
        return _error(f"not found: {exc}")
    except RunClosed as exc:
        return _error(f"run {exc} is closed")
    except Exception as exc:
        log.exception("orchestrator tool %s failed", method.__name__)
        return _error(f"{method.__name__} failed: {type(exc).__name__}: {exc}")


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


_STR = {"type": "string"}
_TITLE = {"type": "string", "maxLength": TITLE_MAX}
_TEXT = {"type": "string", "maxLength": TEXT_MAX}

TOOL_SPECS: list[tuple[str, str, dict[str, Any]]] = [
    (
        "status",
        "Snapshot of the queue, drafts, runs and pending questions.",
        _schema({}, []),
    ),
    (
        "create_task",
        "Create a task in a configured repo (alias). It stays a draft unless "
        "queue or start is true; start runs it now if capacity allows. mode "
        "(default code) picks the role; persona is a name from the status "
        "snapshot (default: the mode's persona); runtime follows the persona.",
        _schema(
            {
                "title": _TITLE,
                "body": _TEXT,
                "repo": _STR,
                "runtime": {"type": "string", "enum": list(RUNTIMES)},
                "mode": {"type": "string", "enum": list(MODES)},
                # No enum: personas are editable and this schema is built once.
                "persona": {"type": "string", "maxLength": PERSONA_NAME_MAX},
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
                "text": _TEXT,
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
        _schema({"text": _TEXT}, ["text"]),
    ),
]
if tuple(name for name, _, _ in TOOL_SPECS) != TOOL_NAMES:  # pragma: no cover
    raise RuntimeError("TOOL_SPECS and policy.TOOL_NAMES disagree")


class OrchestratorTools:
    def __init__(self, manager: RunManager, send_to_user: SendToUser) -> None:
        self.manager = manager
        self.core = manager.core
        self.send_to_user = send_to_user

    def record_tool(
        self, tool_name: str, summary: str | dict[str, Any], ok: bool
    ) -> None:
        """An `orchestrator.tool` event for the dashboard; never raises (a
        tool's effect must not be reported as failed because of the log or
        the summariser). `summary` is a ready summary, or the call's arguments,
        which are summarized here inside the guard."""
        try:
            if not isinstance(summary, str):
                summary = summarize_args(summary)
            self.core.record_event(
                "orchestrator",
                "orchestrator",
                "orchestrator.tool",
                tool=tool_name,
                summary=summary,
                ok=ok,
            )
        except Exception:
            log.exception("could not record orchestrator tool %s", tool_name)

    @_guarded
    async def status(self, args: dict[str, Any]) -> ToolResult:
        # M3c Task 10: the live repo list (repos added while the session is
        # open are missing from the system prompt).
        repos = repos_entry(self.manager.config.repos)
        return _ok({**status_snapshot(self.core), **repos})

    @_guarded
    async def create_task(self, args: dict[str, Any]) -> ToolResult:
        title = _str_arg(args, "title", max_length=TITLE_MAX).strip()
        if not title:
            raise ToolInputError("title is empty")
        body = _str_arg(args, "body", "", max_length=TEXT_MAX)
        repo = _str_arg(args, "repo")
        # Capped so an error never echoes a huge value (Task 8 minor).
        mode = _str_arg(args, "mode", "code", max_length=MODE_MAX)
        runtime_arg = args.get("runtime")
        if runtime_arg is not None and not isinstance(runtime_arg, str):
            raise ToolInputError("runtime must be a string")
        persona_arg = args.get("persona")
        if persona_arg is not None and not isinstance(persona_arg, str):
            raise ToolInputError("persona must be a persona name (a string)")
        if persona_arg is not None and len(persona_arg) > PERSONA_NAME_MAX:
            raise ToolInputError(
                f"persona is longer than {PERSONA_NAME_MAX} characters"
            )
        queue, start = _bool_arg(args, "queue"), _bool_arg(args, "start")
        if runtime_arg is not None and runtime_arg not in RUNTIMES:
            return _error("runtime must be one of: " + ", ".join(RUNTIMES))
        try:
            self.manager.config.repo(repo)
        except KeyError:
            known = ", ".join(r.alias for r in self.manager.config.repos)
            # M3c Task 10: the orchestrator never registers a repo (no tool
            # does); the operator decides.
            return _error(
                f"unknown repo {repo!r}; configured repos: {known or '(none)'}. "
                "It is not registered: ask the operator whether to add it "
                "(Settings > Add repo, or `switchboard repo add owner/name`); "
                "do not register it yourself."
            )
        persona_id = None
        if persona_arg is not None:
            found = self._persona_named(persona_arg)
            if isinstance(found, dict):
                return found
            persona_id = found
        try:
            persona, runtime = choose_for_new_task(
                self.core,
                mode=mode,
                persona_id=persona_id,
                runtime=runtime_arg,
                # Prefer a persona whose runtime can run here (P2).
                available={
                    rt
                    for rt in self.manager.runtimes
                    if not self.manager.unavailable_reason(rt)
                },
            )
        except PersonaMismatch as exc:
            return _error(str(exc))
        # The runtime the persona runs on, not the one the model passed.
        if reason := self.manager.unavailable_reason(runtime):
            return _error(reason)
        task = self.core.create_task(
            title,
            repo,
            body=body,
            runtime=runtime,
            mode=mode,
            persona_id=persona.id if persona else None,
            queued=queue and not start,
        )
        extra = {"mode": task.mode, "persona": persona.name if persona else None}
        if not start:
            return _ok({"task_id": task.id, "status": task.status, **extra})
        return _merge_payload(await self._start(task.id), extra)

    def _persona_named(self, name: str) -> str | ToolResult:
        """The id of the non-archived persona called `name` (trimmed, matched
        by `persona_store.name_key`: NFKC then casefold, as the store's clash
        check, the API and the CLI), or an error result that lists the names
        the model may use (at most PERSONA_LIST_MAX)."""
        wanted = persona_store.name_key(name.strip())
        everyone = persona_store.list_personas(self.core, include_archived=True)
        usable = [p.name for p in everyone if not p.archived]
        active = ", ".join(usable[:PERSONA_LIST_MAX]) or "(none)"
        if len(usable) > PERSONA_LIST_MAX:
            active += f" …and {len(usable) - PERSONA_LIST_MAX} more"
        named = [p for p in everyone if persona_store.name_key(p.name) == wanted]
        # An active persona wins over an archived one of the same name.
        match = next((p for p in named if not p.archived), named[0] if named else None)
        if match is None:
            return _error(f"unknown persona {name!r}; personas: {active}")
        if match.archived:
            return _error(f"persona {match.name} is archived; personas: {active}")
        return match.id

    async def _start(self, task_id: str) -> ToolResult:
        try:
            run = await self.manager.start_task(task_id)
        except (WorkspaceBusy, RuntimeUnavailable) as exc:
            return _error(str(exc))
        except (WorktreeError, PersonaMismatch) as exc:
            return _error(f"task {task_id} could not start: {exc}")
        # M4 Task 11b fixes (I2): the task closed while it was starting.
        except TaskClosedError as exc:
            return _error(f"task {task_id} could not start: {exc}")
        # end M4 Task 11b fixes
        task = self.core.get_task(task_id)
        if run is None:
            # Queued instead (a full queue, or every account of the runtime
            # disabled or cooling down): say why, so the model does not retry.
            return _ok(
                {
                    "task_id": task_id,
                    "status": task.status,
                    # M3c final review: the same note the API gives.
                    "note": capacity.waiting_note(
                        self.core,
                        self._runtime_of(task),
                        skip_percent=self.manager.config.settings.usage_skip_percent,
                        config_hint=capacity.config_hint_of(self.manager.config),
                    ),
                }
            )
        return _ok(
            {
                "task_id": task_id,
                "status": task.status,
                "run_id": run.id,
                "run_status": run.status,
            }
        )

    def _runtime_of(self, task: Task) -> str:
        """The runtime the task's persona resolves to (default_runtime if it
        no longer resolves)."""
        try:
            return persona_resolve.snapshot_for(self.core, task).runtime
        except PersonaMismatch:
            return task.default_runtime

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
        if task.default_runtime not in RUNTIMES:
            return _error("runtime must be one of: " + ", ".join(RUNTIMES))
        for run in self.core.list_runs(task_id=task_id):
            if run.status == "idle":
                return _error(
                    f"task {task_id} has idle run {run.id}; "
                    "use send_to_run to follow up"
                )
            if run.status not in CLOSED_RUN_STATUSES:
                return _error(f"task {task_id} already has run {run.id} ({run.status})")
        # Runtime availability is checked by start_task against the runtime
        # the task's persona resolves to (not task.default_runtime), before
        # any claim, worktree or run; `_start` turns its refusals (and a
        # PersonaMismatch) into readable errors.
        return await self._start(task_id)

    @_guarded
    async def send_to_run(self, args: dict[str, Any]) -> ToolResult:
        run_id = _str_arg(args, "run_id")
        text = _str_arg(args, "text", max_length=TEXT_MAX).strip()
        mode = _str_arg(args, "mode", "queue")
        if not text:
            raise ToolInputError("text is empty")
        if mode not in ("queue", "interrupt"):
            raise ToolInputError("mode must be queue or interrupt")
        if blocked := self._user_only(run_id):
            return blocked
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
        if blocked := self._user_only(run_id):
            return blocked
        try:
            await self.manager.interrupt(run_id)
        except NotFound:
            return _error(f"no run {run_id}")
        except RunClosed:
            return _error(f"run {run_id} is not running")
        return _ok({"run_id": run_id, "interrupted": True})

    def _user_only(self, run_id: str) -> ToolResult | None:
        """Refuse to touch a run blocked on a question only the user answers.

        Sending to a failed run would resume it (an implicit "retry" of its
        failure question); steering or interrupting a waiting run would act
        around a pending permission, approval or decision question.
        """
        try:
            run = self.core.get_run(run_id)
        except NotFound:
            return _error(f"no run {run_id}")
        pending = self.core.pending_question_for(run_id)
        if pending is None and run.status not in USER_ONLY_RUN_STATUSES:
            return None
        what = f"its {pending.kind} question {pending.id}" if pending else "it"
        return _error(
            f"run {run_id} is {run.status} and {what} is waiting for the user; "
            "only the user can answer it"
        )

    def _pending_question(self, run_ids: list[str]) -> ToolResult | None:
        """Refuse to stop or close runs while one has a pending question.

        `stop` cancels the pending question, after which `start_run` accepts
        the task again: stopping a run behind its failure question would be a
        retry the user never chose (ruling final #1).
        """
        for run_id in run_ids:
            pending = self.core.pending_question_for(run_id)
            if pending is not None:
                return _error(
                    f"run {run_id} has a pending {pending.kind} question "
                    f"{pending.id} waiting for the user; only the user can "
                    "answer it"
                )
        return None

    @_guarded
    async def stop_run(self, args: dict[str, Any]) -> ToolResult:
        run_id = _str_arg(args, "run_id")
        if blocked := self._pending_question([run_id]):
            return blocked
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
        runs = [run.id for run in self.core.list_runs(task_id=task_id)]
        if blocked := self._pending_question(runs):
            return blocked
        try:
            task = await self.manager.close_task(task_id, status)
        except NotFound:
            return _error(f"no task {task_id}")
        except WorktreeError as exc:
            return _error(f"task {task_id} could not release its worktree: {exc}")
        return _ok({"task_id": task.id, "status": task.status})

    @_guarded
    async def reply_to_user(self, args: dict[str, Any]) -> ToolResult:
        text = _str_arg(args, "text", max_length=TEXT_MAX).strip()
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
