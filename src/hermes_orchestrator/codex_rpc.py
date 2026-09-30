"""Control a Codex App Server child process over stdio JSON-RPC."""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hermes_orchestrator.processes import ProcessRegistry, register_spawned

_CLIENT_INFO = {
    "name": "hermes_orchestrator",
    "title": "Harness",
    "version": "0.1.0",
}
_MAX_LINE_BYTES = 1024 * 1024
# INFRA-194 (operator ruling): Sol's write scope is narrowed by
# contract and reconciled by ledger, not by credential stripping or an
# OS sandbox. The reviewer keeps the operator's normal environment;
# only our own API key is withheld from the child. A direct exact-head
# merge is permitted and is detected and reconciled into the durable
# receipts before another candidate is admitted.
_SCRUBBED_ENVIRONMENT_KEYS = frozenset({"OPENAI_API_KEY"})
_DEFAULT_NOTIFICATION_LIMIT = 256
#: INFRA-301 (Sol bdad038c): how long a forced teardown keeps verifying
#: that the owned process group is gone after SIGKILL -- descendants of
#: an already-exited leader die on the signal but stay visible until
#: their new parent reaps them -- and how often it re-checks.
_GROUP_REAP_SECONDS = 0.3
_GROUP_POLL_SECONDS = 0.01
_METHOD_NOT_FOUND = -32601

_STABLE_METHODS = frozenset(
    {
        "account/read",
        "account/rateLimits/read",
        "model/list",
        "review/start",
        "thread/archive",
        "thread/list",
        "thread/metadata/update",
        "thread/goal/set",
        "thread/name/set",
        "thread/section/move",
        "threadSection/list",
        "thread/items/list",
        "thread/queue/list",
        "thread/queue/start",
        "thread/read",
        "thread/resume",
        "thread/start",
        "thread/turns/list",
        "thread/unarchive",
        "thread/unsubscribe",
        "turn/interrupt",
        "turn/start",
    }
)
_CLOSED = object()


ProcessFactory = Callable[..., Awaitable[asyncio.subprocess.Process]]


# The installed Codex application binary. The daemon runs under cmux's
# minimal shell environment where a PATH-resolved bare "codex" fails
# with exit 127, so the App Server always launches through a validated
# absolute path.
CODEX_BINARY = "/Applications/Codex.app/Contents/Resources/codex"


#: The Codex app's control socket that ``codex app-server proxy`` relays
#: to by default. Present only when the desktop app (or its managed
#: daemon) exposes the control endpoint on this host.
DEFAULT_CONTROL_SOCKET = Path.home() / ".codex" / "app-server-control" / (
    "app-server-control.sock"
)

#: The one supported adapter that is missing on this host (INFRA-223,
#: 2026-09-03): the Codex desktop app owns its threads through
#: ``~/.codex/ipc/ipc.sock`` and implements the owner-routed
#: ``thread-follower-start-turn`` request there, but no shipped client
#: (``codex app-server proxy --sock``, plain JSON-RPC) is accepted by that
#: socket. Until one exists, ownership-sensitive turn starts are blocked
#: with this exact reason rather than launched through a transport that
#: becomes the turn's owner and interrupts it on exit.
MISSING_OWNER_ADAPTER = (
    "no desktop-owned control endpoint: missing supported adapter for the "
    "Codex desktop IPC socket (~/.codex/ipc/ipc.sock, owner-routed "
    "thread-follower-start-turn); the stdio app-server launch is refused "
    "for turn start because it owns and interrupts the started turn"
)


def _validate_executable(executable: str | None) -> str:
    resolved = executable if executable is not None else CODEX_BINARY
    if not Path(resolved).is_absolute():
        raise ValueError(
            "the codex app-server executable must be an absolute path"
        )
    return resolved


def app_server_command(executable: str | None = None) -> list[str]:
    """Return the stable argv that launches a bounded App Server on stdio.

    Used by read/resume clients (thread status, channel recovery,
    verdict settlement). It is NEVER used to start a queued Sol turn:
    a stdio App Server becomes the owner of the turn it starts and
    interrupts it on exit (INFRA-223, turn 01a0655d… after 348 ms) --
    see :func:`owner_control_command`.

    Only an absolute executable path is accepted; a bare or relative
    name would resolve through the caller's PATH and reproduce the
    observed exit-127 launch failure under cmux's minimal environment.
    """
    return [_validate_executable(executable), "app-server", "--listen", "stdio://"]


def owner_control_command(
    executable: str | None = None, *, socket_path: str | None = None
) -> list[str] | None:
    """Return the argv that relays to the Codex desktop's OWN app-server
    control socket, or ``None`` when no desktop-owned endpoint exists.

    Sol corrections b4c58b13 / 9112146a (Critical): the proxy is
    selected only when the exact pinned ``socket_path`` or
    :data:`DEFAULT_CONTROL_SOCKET` is present as a socket. There is no
    stdio fallback here -- a caller that needs the owner path and gets
    ``None`` must fail closed with :data:`MISSING_OWNER_ADAPTER`.
    """
    resolved = _validate_executable(executable)
    if socket_path is not None and not Path(socket_path).is_absolute():
        raise ValueError(
            "the codex app-server control socket must be an absolute path"
        )
    endpoint = Path(socket_path) if socket_path is not None else DEFAULT_CONTROL_SOCKET
    if not endpoint.is_socket():
        return None
    command = [resolved, "app-server", "proxy"]
    if socket_path is not None:
        command.extend(["--sock", socket_path])
    return command


class CodexUnavailable(RuntimeError):
    """Raised when the App Server cannot serve requests."""


class CodexTimeout(TimeoutError):
    """Raised when one request exceeds its explicit timeout."""


_MAX_ERROR_MESSAGE_LENGTH = 240


def _sanitize_error_message(message: str) -> str | None:
    """Collapse a raw JSON-RPC error message for bounded predicates.

    Embedded newlines and runs of whitespace are collapsed to single
    spaces (making the result exactly one line) and the result is
    truncated to a bounded length. Absolute filesystem paths inside the
    message are local and are left as-is. The detail is deliberately
    excluded from exception rendering because it is not redacted.
    """

    collapsed = " ".join(message.split())
    if not collapsed:
        return None
    return collapsed[:_MAX_ERROR_MESSAGE_LENGTH]


#: INFRA-544: :attr:`CodexRequestFailed.refusal_code` for ``thread/read``
#: rejected ``-32600``, split by what the error shows (correction
#: 85b5532d): an ``is archived`` message, else a thread not loaded here.
THREAD_READ_ARCHIVED = "thread_read_archived"
THREAD_READ_NOT_LOADED = "thread_read_not_loaded"
THREAD_READ_REJECTED_UNKNOWN = "thread_read_rejected_unknown"
#: The message fragments a not-loaded thread/read -32600 is observed with.
_THREAD_NOT_LOADED_MARKERS = ("not loaded", "not found")


class CodexRequestFailed(RuntimeError):
    """Raised for a JSON-RPC error response with bounded predicate detail.

    ``message`` is single-line and bounded, but not redacted or included
    in ``str(error)``. A caller matching it (for example archived-thread
    recovery) must treat ``None`` as "unknown reason".
    """

    def __init__(
        self, method: str, code: int | None, message: str | None = None
    ) -> None:
        sanitized = (
            _sanitize_error_message(message)
            if isinstance(message, str)
            else None
        )
        text = f"{method} failed with Codex error code {code}"
        super().__init__(text)
        self.method = method
        self.code = code
        self.message = sanitized

    @property
    def refusal_code(self) -> str | None:
        """INFRA-544: the typed refusal code for a raw JSON-RPC rejection
        agents kept meeting, so it is never reported as bare
        ``thread/read -32600`` text.

        ``-32600`` on ``thread/read`` covers an archived thread, a thread
        the App Server has not loaded, and a seat runtime cell sent to it
        by a stale ``config/roles.yaml`` (the case ``candidate submit``
        already types as ``seat_runtime_thread_unavailable``, INFRA-539,
        from the channel binding -- the error alone cannot show it). The
        message is the one observable split: ``is archived`` (the
        predicate ``codex_merger`` recovers on), an observed ``not
        loaded``/``not found``, or -- no message, or any other text --
        ``thread_read_rejected_unknown``, never guessed as not loaded.
        """

        if self.method != "thread/read" or self.code != -32600:
            return None
        message = self.message if isinstance(self.message, str) else ""
        if "is archived" in message:
            return THREAD_READ_ARCHIVED
        lowered = message.lower()
        if any(marker in lowered for marker in _THREAD_NOT_LOADED_MARKERS):
            return THREAD_READ_NOT_LOADED
        return THREAD_READ_REJECTED_UNKNOWN


@dataclass(frozen=True, slots=True)
class RpcNotification:
    """One server-initiated notification."""

    method: str
    params: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CodexAccount:
    """Redacted account state safe for persistence."""

    account_type: str | None
    plan_type: str | None
    requires_openai_auth: bool

    @property
    def is_chatgpt(self) -> bool:
        """Report whether the server is using ChatGPT authentication."""

        return self.account_type == "chatgpt"


@dataclass(frozen=True, slots=True)
class CodexRateLimits:
    """Snapshot of the ChatGPT rate-limit surface."""

    primary_used_percent: int | None
    secondary_used_percent: int | None
    primary_resets_at: int | None
    reached: bool


def parse_rate_limits(result: dict[str, Any]) -> CodexRateLimits:
    """Build a redacted snapshot from an account/rateLimits/read result."""

    snapshot = result.get("rateLimits")
    if not isinstance(snapshot, dict):
        snapshot = {}
    primary = snapshot.get("primary") or {}
    secondary = snapshot.get("secondary") or {}
    return CodexRateLimits(
        primary_used_percent=primary.get("usedPercent"),
        secondary_used_percent=secondary.get("usedPercent"),
        primary_resets_at=primary.get("resetsAt"),
        reached=snapshot.get("rateLimitReachedType") is not None,
    )


class CodexRpcClient:
    """Restartable stdio JSON-RPC client for the Codex App Server."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        base_env: Mapping[str, str] | None = None,
        process_factory: ProcessFactory = asyncio.create_subprocess_exec,
        handshake_timeout: float = 10.0,
        termination_timeout: float = 5.0,
        notification_limit: int = _DEFAULT_NOTIFICATION_LIMIT,
        processes: ProcessRegistry | None = None,
        project_key: str = "merger",
    ) -> None:
        if not command:
            raise ValueError("codex command must not be empty")
        if handshake_timeout <= 0:
            raise ValueError("handshake timeout must be positive")
        if termination_timeout <= 0:
            raise ValueError("termination timeout must be positive")
        if notification_limit <= 0:
            raise ValueError("notification limit must be positive")
        self._command = tuple(command)
        self._base_env = dict(os.environ if base_env is None else base_env)
        self._process_factory = process_factory
        self._handshake_timeout = handshake_timeout
        self._termination_timeout = termination_timeout
        self._notification_limit = notification_limit
        self._process: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._failure: str | None = "codex client not started"
        self._dropped = 0
        self._notifications: asyncio.Queue[RpcNotification | object] = (
            asyncio.Queue(maxsize=notification_limit)
        )
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._kill_task: asyncio.Task[None] | None = None
        self._processes = processes
        self._project_key = project_key
        self._lease_id: str | None = None
        # INFRA-301 (Sol 033eafc2): process-group ids whose custody this
        # client has RETIRED -- the group was verified gone and its lease
        # released -- so no later close/abort/terminate may signal that
        # numeric id again (the kernel may have reused it for a foreign
        # group). A group whose disappearance was never established is
        # never retired and stays retryable.
        self._retired_pgids: set[int] = set()

    @property
    def dropped_notifications(self) -> int:
        """Count notifications discarded because the queue was full."""

        return self._dropped

    async def start(self) -> None:
        """Launch the child and complete the initialize handshake."""

        process = self._process
        if (
            self._failure is None
            and process is not None
            and process.returncode is None
        ):
            raise RuntimeError("codex client is already running")
        await self._reap_tasks()
        if self._process is not None and self._process.returncode is None:
            await self._terminate(self._process)
        environment = {
            key: value
            for key, value in self._base_env.items()
            if key not in _SCRUBBED_ENVIRONMENT_KEYS
        }
        process = await self._process_factory(
            *self._command,
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=_MAX_LINE_BYTES,
        )
        # A freshly spawned session is ours before any startup failure
        # can call cleanup, even if its numeric group id was retired.
        self._retired_pgids.discard(process.pid)
        if process.stdin is None or process.stdout is None or process.stderr is None:
            await self._terminate(process)
            raise RuntimeError("codex app-server pipes are unavailable")
        self._lease_id = await register_spawned(
            self._processes,
            process,
            project_key=self._project_key,
            kind="codex_app_server",
            executable=self._command[0],
            terminate=self._terminate,
        )
        self._process = process
        self._pending = {}
        self._next_id = 0
        self._failure = None
        self._dropped = 0
        self._notifications = asyncio.Queue(maxsize=self._notification_limit)
        self._stderr_task = asyncio.create_task(self._drain(process.stderr))
        self._reader_task = asyncio.create_task(self._read_loop(process))
        try:
            await self._roundtrip(
                "initialize",
                {"clientInfo": dict(_CLIENT_INFO)},
                self._handshake_timeout,
            )
        except BaseException:
            await self.close()
            raise
        self._write({"method": "initialized", "params": {}})

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        """Send one stable request and return its result object."""

        if method not in _STABLE_METHODS:
            raise ValueError(f"{method} is not a stable Codex App Server method")
        return await self._roundtrip(method, params, timeout)

    async def notifications(self) -> AsyncIterator[RpcNotification]:
        """Stream server notifications until the connection ends.

        The queue supports exactly one consumer per connection.
        """

        while True:
            item = await self._notifications.get()
            if item is _CLOSED:
                return
            assert isinstance(item, RpcNotification)
            yield item

    async def read_account(self, timeout: float = 10.0) -> CodexAccount:
        """Read the account type without persisting identity details."""

        result = await self.request(
            "account/read", {"refreshToken": False}, timeout
        )
        account = result.get("account")
        if not isinstance(account, dict):
            account = {}
        return CodexAccount(
            account_type=account.get("type"),
            plan_type=account.get("planType"),
            requires_openai_auth=bool(result.get("requiresOpenaiAuth")),
        )

    async def read_rate_limits(self, timeout: float = 10.0) -> CodexRateLimits:
        """Read the ChatGPT rate-limit snapshot."""

        result = await self.request("account/rateLimits/read", None, timeout)
        return parse_rate_limits(result)

    async def interrupt(
        self, thread_id: str, turn_id: str, timeout: float = 10.0
    ) -> None:
        """Interrupt one exact turn on one exact thread."""

        await self.request(
            "turn/interrupt",
            {"threadId": thread_id, "turnId": turn_id},
            timeout,
        )

    async def close(self) -> None:
        """Fail pending work and stop the child process group -- the WHOLE
        owned group, not merely its leader (INFRA-301, Sol bdad038c): a
        descendant that outlives the leader still holds the group and
        the stdio pipes, so the group is killed and verified gone even
        when the leader has already exited, and the registry lease is
        settled only once no member survives."""

        self._fail_connection("codex client closed")
        process = self._process
        if (
            process is not None
            and process.returncode is None
            and process.pid not in self._retired_pgids
        ):
            if process.stdin is not None:
                with suppress(OSError):
                    process.stdin.close()
            if not await self._wait_leader(process, self._termination_timeout):
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
        if await self._settle_group(process):
            self._release_lease(process)
        await self._reap_tasks()

    async def abort(self) -> None:
        """Forced, bounded teardown for a deadline-bound caller (INFRA-301,
        Sol 1eab7d17 C03 / bdad038c): fail pending work, SIGKILL the
        whole process group at once -- no TERM grace, no wait for a
        graceful exit -- reap the leader, verify no member of the owned
        group survives (a descendant can outlive an already-exited
        leader), settle the registry lease ONLY once the group is gone,
        and reap the reader tasks. Safe to call before ``start``, after
        ``close``, or after a cancelled ``close`` left the child alive;
        idempotent -- a repeat call re-verifies (and re-kills) a group
        that survived the previous one; never raises for a child that
        is already gone."""

        self._fail_connection("codex client aborted")
        process = self._process
        if (
            process is not None
            and process.returncode is None
            and process.pid not in self._retired_pgids
        ):
            if process.stdin is not None:
                with suppress(OSError):
                    process.stdin.close()
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        if await self._settle_group(process):
            self._release_lease(process)
        await self._reap_tasks()

    async def _settle_group(
        self, process: asyncio.subprocess.Process | None
    ) -> bool:
        """Kill and verify the whole owned group, THEN reap the leader,
        each bounded -- never the other way round. ``Process.wait()``
        resolves only once the leader is reaped AND every stdio pipe
        has disconnected, so a descendant that survived the first
        group signal (one forked at the very instant it was sent) and
        still holds the pipes would block an unbounded wait forever;
        :meth:`_kill_group` re-signals and verifies first, and the
        leader reap is then given the same bounded window. Returns
        ``True`` only when no group member survives and the leader's
        exit has been observed -- the only state in which registry
        custody may be settled."""

        if process is None:
            return True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _GROUP_REAP_SECONDS
        group_gone = await self._kill_group(process, deadline=deadline)
        leader_reaped = await self._wait_leader(
            process, max(0.0, deadline - loop.time())
        )
        settled = group_gone and leader_reaped
        if settled:
            # Sol 033eafc2: custody is retired exactly once the group is
            # conclusively gone -- from here on this numeric group id is
            # never signalled by this client again, and the retired
            # process is dropped so a repeat close/abort has nothing to
            # act on.
            self._retired_pgids.add(process.pid)
            if self._process is process:
                self._process = None
        return settled

    @staticmethod
    async def _wait_leader(
        process: asyncio.subprocess.Process, timeout: float
    ) -> bool:
        """Wait, bounded, for the LEADER's exit to be observed -- its
        return code, which asyncio records as soon as the child watcher
        reaps it -- rather than for ``Process.wait()``, which also
        waits for every stdio pipe to disconnect and therefore never
        returns while a surviving descendant holds one (Sol bdad038c).
        Returns whether the exit was observed within ``timeout``."""

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while process.returncode is None:
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(_GROUP_POLL_SECONDS)
        return True

    async def _kill_group(
        self,
        process: asyncio.subprocess.Process,
        *,
        deadline: float | None = None,
    ) -> bool:
        """SIGKILL every member of the owned process group -- the child is
        launched with ``start_new_session=True``, so the group id is its
        own pid -- whether or not the leader has already exited, then
        verify, until ``deadline`` (loop time; defaults to
        :data:`_GROUP_REAP_SECONDS` from now), that no member survives
        (``killpg(pgid, 0)`` raising ``ProcessLookupError``). The
        signal is re-sent on every poll, so a member forked at the
        instant of an earlier signal cannot slip past it. A
        ``PermissionError`` is the kernel refusing to signal a member
        that is mid-exit (observed on macOS in the instant after
        SIGKILL), never a foreign group -- it is polled through, not
        read as failure. Returns ``True`` once the group is gone,
        ``False`` when a member still survives at the deadline --
        callers must NOT settle registry custody on ``False``."""

        pgid = process.pid
        if pgid in self._retired_pgids:
            # Verified gone earlier and custody retired: never signal
            # a numeric id that may now belong to a foreign group.
            return True
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + _GROUP_REAP_SECONDS
        while True:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
            await asyncio.sleep(_GROUP_POLL_SECONDS)
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
            if loop.time() >= deadline:
                return False

    def _release_lease(self, process: asyncio.subprocess.Process | None) -> None:
        if self._lease_id is None or self._processes is None:
            return
        exit_code = process.returncode if process is not None else None
        with suppress(Exception):  # lease may already be settled elsewhere
            self._processes.mark_exited(self._lease_id, exit_code=exit_code)
        self._lease_id = None

    async def _roundtrip(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        if timeout <= 0:
            raise ValueError("request timeout must be positive")
        if self._failure is not None:
            raise CodexUnavailable(self._failure)
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[request_id] = future
        message: dict[str, Any] = {"method": method, "id": request_id}
        message["params"] = {} if params is None else params
        with suppress(OSError):
            self._write(message)
        try:
            response = await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            raise CodexTimeout(
                f"{method} timed out after {timeout} seconds"
            ) from None
        finally:
            self._pending.pop(request_id, None)
        if "error" in response:
            error = response["error"]
            code = error.get("code")
            message = error.get("message")
            raise CodexRequestFailed(
                method,
                code if isinstance(code, int) else None,
                message if isinstance(message, str) else None,
            )
        return response["result"]

    def _write(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise CodexUnavailable("codex app-server stdin is unavailable")
        line = json.dumps(message, sort_keys=True, separators=(",", ":"))
        process.stdin.write(line.encode("utf-8") + b"\n")

    async def _read_loop(self, process: asyncio.subprocess.Process) -> None:
        stdout = process.stdout
        if stdout is None:
            return
        try:
            while True:
                try:
                    line = await stdout.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    self._fail_closed(
                        process, "codex protocol violation: oversized JSONL line"
                    )
                    return
                if not line:
                    code = await process.wait()
                    if self._failure is None:
                        self._fail_connection(
                            f"codex app-server exited with exit code {code}"
                        )
                    return
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    self._fail_closed(
                        process, "codex protocol violation: malformed JSON line"
                    )
                    return
                if not isinstance(message, dict):
                    raise ValueError("top-level message is not an object")
                self._dispatch(message)
        except Exception:
            self._fail_closed(
                process, "codex protocol violation: unprocessable server message"
            )

    def _fail_closed(
        self, process: asyncio.subprocess.Process, reason: str
    ) -> None:
        self._fail_connection(reason)
        self._kill_task = asyncio.get_running_loop().create_task(
            self._terminate(process)
        )

    def _dispatch(self, message: dict[str, Any]) -> None:
        if "method" in message and "id" in message:
            with suppress(CodexUnavailable, OSError):
                self._write(
                    {
                        "id": message["id"],
                        "error": {
                            "code": _METHOD_NOT_FOUND,
                            "message": "server-initiated requests are not supported",
                        },
                    }
                )
            return
        if "id" in message:
            identifier = message.get("id")
            if type(identifier) is not int:
                raise ValueError("response id is not an integer")
            if ("result" in message) == ("error" in message):
                raise ValueError(
                    "response must carry exactly one of result or error"
                )
            if "result" in message and not isinstance(message["result"], dict):
                raise ValueError("response result is not an object")
            if "error" in message and not isinstance(message["error"], dict):
                raise ValueError("response error is not an object")
            future = self._pending.pop(identifier, None)
            if future is not None and not future.done():
                future.set_result(message)
            return
        method = message.get("method")
        if not isinstance(method, str):
            raise ValueError("notification method is not a string")
        params = message.get("params", {})
        if not isinstance(params, dict):
            raise ValueError("notification params is not an object")
        if self._failure is not None:
            return
        self._enqueue(RpcNotification(method=method, params=params))

    def _enqueue(self, item: RpcNotification | object) -> None:
        while True:
            try:
                self._notifications.put_nowait(item)
                return
            except asyncio.QueueFull:
                with suppress(asyncio.QueueEmpty):
                    self._notifications.get_nowait()
                    self._dropped += 1

    def _fail_connection(self, reason: str) -> None:
        if self._failure is None:
            self._failure = reason
            self._enqueue(_CLOSED)
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(CodexUnavailable(reason))

    async def _reap_tasks(self) -> None:
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        tasks = [
            task
            for task in (self._kill_task, self._reader_task, self._stderr_task)
            if task is not None
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._kill_task = None
        self._reader_task = None
        self._stderr_task = None

    async def _terminate(self, process: asyncio.subprocess.Process) -> None:
        if process.pid in self._retired_pgids:
            return
        if process.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            await self._wait_leader(process, self._termination_timeout)
        # Sol bdad038c: the leader's exit never settles the GROUP -- a
        # descendant may still hold it and the pipes -- and the leader
        # reap after a kill is bounded for the same reason.
        await self._settle_group(process)

    @staticmethod
    async def _drain(stream: asyncio.StreamReader) -> None:
        while await stream.read(65536):
            pass
