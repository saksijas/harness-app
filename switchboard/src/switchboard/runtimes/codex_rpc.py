"""Codex app-server JSON-RPC over stdio: newline-delimited JSON, no "jsonrpc" key."""

import asyncio
import contextlib
import json
import logging
import os
import signal
from collections.abc import Awaitable, Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

from switchboard.activity import redact
from switchboard.runtimes.base import REQUEST_WITHDRAWN

log = logging.getLogger(__name__)

MAX_LINE_BYTES = 4 * 1024 * 1024
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
CLIENT_INFO = {"name": "switchboard", "title": "Switchboard", "version": "0.1.0"}
RESOLVED = "serverRequest/resolved"
STDERR_TAIL = 1000

Notify = Callable[[str, dict[str, Any]], Awaitable[None]]
Serve = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
Exited = Callable[[str], Awaitable[None]]


class CodexUnavailable(Exception):
    pass


class CodexRpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class CodexConnection:
    def __init__(
        self,
        command: Sequence[str],
        env: Mapping[str, str],
        cwd: Path,
        *,
        on_notification: Notify,
        on_request: Serve,
        on_exit: Exited,
        handshake_timeout: float = 20.0,
        # M4 Task 13b: `initialize` capabilities (None = none sent, as
        # before); `{"experimentalApi": True}` only for the routine tool.
        capabilities: dict[str, Any] | None = None,
        # end M4 Task 13b
    ) -> None:
        self._command, self._env, self._cwd = list(command), dict(env), cwd
        self._on_notification, self._on_request = on_notification, on_request
        self._on_exit, self._handshake_timeout = on_exit, handshake_timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._queue: asyncio.Queue[tuple[str, Any, Any]] = asyncio.Queue()
        self._serving: set[asyncio.Task[None]] = set()
        # server request id -> the task serving it, until it replies
        self._serving_ids: dict[int | str, asyncio.Task[None]] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._failure: str | None = None
        self._closed = False
        self._closing: asyncio.Future[None] | None = None
        self._pgid: int | None = None
        self._stderr = bytearray()
        self._capabilities = dict(capabilities) if capabilities else None  # M4 Task 13b

    @property
    def alive(self) -> bool:
        return self._failure is None and not self._closed and self._proc is not None

    # M4R Task 3: the app-server's process group, read-only (pid == pgid:
    # start_new_session). None before start() and once the connection is
    # closed or has failed: a reaped group's id may name another process.
    @property
    def pgid(self) -> int | None:
        return self._pgid if self.alive else None

    # end M4R Task 3

    async def start(self) -> None:
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self._command,
                env=self._env,
                cwd=self._cwd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=MAX_LINE_BYTES,
            )
        except OSError as exc:
            raise CodexUnavailable(f"cannot start codex: {exc}") from exc
        self._pgid = self._proc.pid  # start_new_session: pid == pgid
        self._tasks = [
            asyncio.create_task(self._read_loop(self._proc)),
            asyncio.create_task(self._drain_stderr(self._proc)),
            asyncio.create_task(self._notifier()),
        ]
        try:
            init: dict[str, Any] = {"clientInfo": CLIENT_INFO}
            if self._capabilities:  # M4 Task 13b
                init["capabilities"] = self._capabilities
            await self.request("initialize", init, self._handshake_timeout)
            self._write({"method": "initialized", "params": {}})
        except BaseException:
            await self.close(grace=0.2)
            raise

    async def request(
        self, method: str, params: dict[str, Any], timeout: float = 60.0
    ) -> dict[str, Any]:
        if self._failure is not None or self._closed:
            raise CodexUnavailable(self._failure or "connection closed")
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[request_id] = future
        try:
            self._write({"id": request_id, "method": method, "params": params})
            response = await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(request_id, None)
        if "error" in response:
            err = response["error"]
            raise CodexRpcError(
                int(err.get("code", INTERNAL_ERROR)), str(err.get("message", ""))
            )
        return response.get("result") or {}

    def _write(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise CodexUnavailable(self._failure or "codex stdin is closed")
        try:
            proc.stdin.write(
                json.dumps(message, separators=(",", ":")).encode() + b"\n"
            )
        except (OSError, RuntimeError) as exc:
            raise CodexUnavailable(f"cannot write to codex: {exc}") from exc

    def _tail(self) -> str:
        text = redact(self._stderr.decode(errors="replace")).strip()
        return f": {text}" if text else ""

    def _fail(self, reason: str) -> None:
        if self._failure is not None:
            return
        self._failure = reason
        for future in self._pending.values():
            if not future.done():
                future.set_exception(CodexUnavailable(reason))
        self._queue.put_nowait(("exit", reason, None))

    def _fail_closed(self, reason: str) -> None:
        self._fail(reason)
        self._signal_group(signal.SIGKILL)
        if self._proc is not None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.kill()

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr
        while chunk := await proc.stderr.read(4096):
            self._stderr = (self._stderr + chunk)[-STDERR_TAIL:]

    async def _read_loop(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    return self._fail_closed("protocol violation: oversized line")
                if not line:
                    code = await proc.wait()
                    return self._fail(
                        f"codex app-server exited with code {code}{self._tail()}"
                    )
                try:
                    message = json.loads(line)
                    self._dispatch(message)
                except ValueError as exc:
                    return self._fail_closed(f"protocol violation: {exc}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_closed(f"protocol violation: {exc!r}")

    def _dispatch(self, message: Any) -> None:
        if not isinstance(message, dict):
            raise ValueError("message is not an object")
        method, ident = message.get("method"), message.get("id")
        params = message.get("params")
        if params is None:
            params = {}
        if method is not None and not isinstance(params, dict):
            if ident is None:
                log.warning(
                    "dropping codex notification %s: params not an object", method
                )
            else:
                with contextlib.suppress(CodexUnavailable):
                    self._write(
                        {
                            "id": ident,
                            "error": {
                                "code": INVALID_PARAMS,
                                "message": "params must be an object",
                            },
                        }
                    )
            return
        if method is not None and ident is not None:
            task = asyncio.create_task(self._serve(ident, str(method), params))
            self._serving.add(task)
            task.add_done_callback(self._serving.discard)
            if isinstance(ident, int | str) and not isinstance(ident, bool):
                self._serving_ids[ident] = task
                task.add_done_callback(partial(self._forget, ident))
        elif method is not None:
            if method == RESOLVED:
                self._resolved(params.get("requestId"))
            self._queue.put_nowait(("note", str(method), params))
        elif type(ident) is int and ("result" in message) != ("error" in message):
            future = self._pending.get(ident)
            if future is not None and not future.done():
                future.set_result(message)
        else:
            raise ValueError("unrecognised message")

    def _forget(self, ident: int | str, task: asyncio.Task[None]) -> None:
        if self._serving_ids.get(ident) is task:
            del self._serving_ids[ident]

    def _resolved(self, ident: Any) -> None:
        """Codex no longer needs an answer (e.g. the turn was interrupted):
        stop serving it. The cancelled task sends no reply; whoever was asked
        (the operator) sees the question withdrawn."""
        if not isinstance(ident, int | str) or isinstance(ident, bool):
            return
        task = self._serving_ids.pop(ident, None)
        if task is not None and not task.done():
            task.cancel(REQUEST_WITHDRAWN)

    async def _notifier(self) -> None:
        while True:
            kind, a, b = await self._queue.get()
            if kind == "stop":
                return
            if kind == "exit":
                if not self._closed:
                    try:
                        await self._on_exit(a)
                    except Exception:
                        log.exception("codex exit handler failed")
                return
            try:
                await self._on_notification(a, b)
            except Exception:
                log.exception("handling codex notification %s failed", a)

    async def _serve(self, ident: Any, method: str, params: dict[str, Any]) -> None:
        try:
            reply: dict[str, Any] = {
                "id": ident,
                "result": await self._on_request(method, params),
            }
        except CodexRpcError as exc:
            reply = {"id": ident, "error": {"code": exc.code, "message": exc.message}}
        except asyncio.CancelledError:
            raise  # closing: nobody is listening for a reply
        except Exception as exc:
            log.exception("serving codex request %s failed", method)
            reply = {
                "id": ident,
                "error": {"code": INTERNAL_ERROR, "message": type(exc).__name__},
            }
        try:
            self._write(reply)
        except (TypeError, ValueError):  # result not JSON-serialisable
            log.exception("codex request %s result cannot be encoded", method)
            error = {"code": INTERNAL_ERROR, "message": "unserialisable result"}
            with contextlib.suppress(CodexUnavailable):
                self._write({"id": ident, "error": error})
        except CodexUnavailable:
            pass

    async def close(self, grace: float = 3.0) -> None:
        if self._closing is not None:
            # Another close() is in flight: wait until the process is reaped.
            me = asyncio.current_task()
            if me in self._tasks:
                return  # the notifier waiting on itself would deadlock
            await asyncio.shield(self._closing)
            return
        self._closed = True
        self._closing = asyncio.get_running_loop().create_future()
        try:
            await self._shutdown(grace)
        finally:
            if not self._closing.done():
                self._closing.set_result(None)

    def _signal_group(self, sig: int) -> None:
        if self._pgid is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self._pgid, sig)

    def _group_alive(self) -> bool:
        if self._pgid is None:
            return False
        try:
            os.killpg(self._pgid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    async def _wait_group_gone(self, grace: float) -> bool:
        deadline = asyncio.get_running_loop().time() + grace
        while self._group_alive():
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(0.02)
        return True

    async def _shutdown(self, grace: float) -> None:
        proc = self._proc
        for future in self._pending.values():
            if not future.done():
                future.set_exception(CodexUnavailable("connection closed"))
        self._queue.put_nowait(("stop", None, None))  # release the notifier
        if proc is not None:
            if proc.returncode is None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()  # EOF is the polite shutdown
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), grace)
            # Whatever Codex spawned shares its session: stop the whole group,
            # SIGTERM first, SIGKILL after the grace period.
            if self._group_alive():
                self._signal_group(signal.SIGTERM)
                if not await self._wait_group_gone(grace):
                    self._signal_group(signal.SIGKILL)
                    await self._wait_group_gone(grace)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        # close() can be reached from inside the notifier (exit -> failed ->
        # close): never cancel or await the task we are running in.
        me = asyncio.current_task()
        others = [t for t in [*self._tasks, *self._serving] if t is not me]
        for task in others:
            task.cancel()
        await asyncio.gather(*others, return_exceptions=True)
