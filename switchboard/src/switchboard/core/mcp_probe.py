"""049 Task 3: probe an MCP server once for its tool list (spec §7).

stdio: the command runs exactly as a session would start it (cwd `/`, the
to_sdk wrapper's fixed start dir), in a new process group, with a minimal
environment (PATH, HOME, LANG) plus the install's own env values; Core
speaks newline-delimited JSON-RPC (`initialize`, `notifications/initialized`,
`tools/list` with its cursor), then kills the group. 30 s, 2 MB of stdout,
stderr kept only for the error line.

http/sse: `initialize` and `tools/list` over streamable HTTP with httpx (the
install's header values), 30 s, the response capped; a 401 with
`WWW-Authenticate` is an OAuth server, not supported in v1 (D8).

Only each tool's `name` and `read_only` (`annotations.readOnlyHint is
true`) are kept. Descriptions are untrusted text and are never stored. A
ProbeError's text is one cleaned line with every install value redacted.
"""

# 049 Task 3
import asyncio
import contextlib
import json
import os
import re
import signal
from collections.abc import Iterable
from typing import Any

import httpx

from switchboard.core.mcp_pins import FIXED_CWD, ServerDef
from switchboard.steps import clean

TIMEOUT = 30.0
CAP = 2 * 1024 * 1024
MAX_TOOLS = 200
MAX_PAGES = 20
STDERR_KEEP = 4096
PROTOCOL = "2025-06-18"
TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
KEEP_ENV = ("PATH", "HOME", "LANG")
OAUTH = "this server needs OAuth sign-in, which Switchboard does not support yet"
CLIENT = {"name": "switchboard", "version": "1"}


class ProbeError(Exception):
    """The probe failed; the text is one line, safe to store and show."""


def redact_values(text: str, values: Iterable[str]) -> str:
    """`text` with every install value (at least 4 characters) replaced."""
    for v in sorted({v for v in values if v and len(v) >= 4}, key=len, reverse=True):
        text = text.replace(v, "[redacted]")
    return text


def _fail(text: str, d: ServerDef) -> ProbeError:
    line = clean(redact_values(text, [*d.env.values(), *d.headers.values()]))
    return ProbeError(line or "the server failed")


def scrubbed_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
    env.update(extra)
    return env


def _tools(result: Any, d: ServerDef) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        raise _fail("the server's tools/list answer has no tool list", d)
    out = []
    for t in result["tools"]:
        name = t.get("name") if isinstance(t, dict) else None
        if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
            raise _fail("the server lists a tool with a name agents cannot call", d)
        ann = t.get("annotations")
        read_only = isinstance(ann, dict) and ann.get("readOnlyHint") is True
        out.append({"name": name, "read_only": read_only})
    cursor = result.get("nextCursor")
    return out, cursor if isinstance(cursor, str) and cursor else None


def _add(tools: list[dict[str, Any]], page: list[dict[str, Any]], d: ServerDef) -> None:
    seen = {t["name"] for t in tools}
    for t in page:
        if t["name"] not in seen:
            tools.append(t)
            seen.add(t["name"])
    if len(tools) > MAX_TOOLS:
        raise _fail(f"the server lists more than {MAX_TOOLS} tools", d)


def _request(rid: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}


def _init_params() -> dict[str, Any]:
    return {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": CLIENT}


def _rpc_error(msg: dict[str, Any], d: ServerDef) -> ProbeError:
    err = msg.get("error")
    text = err.get("message") if isinstance(err, dict) else None
    return _fail(f"the server answered an error: {text or 'unknown'}", d)


# --- stdio ----------------------------------------------------------------------


class _Stdio:
    def __init__(self, proc: asyncio.subprocess.Process, cap: int, d: ServerDef):
        self.proc = proc
        self.cap = cap
        self.read = 0
        self.d = d
        self.stderr = bytearray()

    async def drain_stderr(self) -> None:
        assert self.proc.stderr is not None
        while chunk := await self.proc.stderr.read(4096):
            self.stderr += chunk
            del self.stderr[:-STDERR_KEEP]

    async def send(self, msg: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg).encode() + b"\n")
        await self.proc.stdin.drain()

    async def answer(self, rid: int) -> Any:
        assert self.proc.stdout is not None
        while True:
            try:
                line = await self.proc.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError) as exc:
                raise _fail(
                    "the server wrote more than the probe reads", self.d
                ) from exc
            if not line:
                raise _fail(self.exit_line(), self.d)
            self.read += len(line)
            if self.read > self.cap:
                raise _fail("the server wrote more than the probe reads", self.d)
            try:
                msg = json.loads(line)
            except ValueError:
                continue  # a log line on stdout
            if not isinstance(msg, dict):
                continue
            if "method" in msg and "id" in msg:  # a request to us
                reply: dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"]}
                if msg["method"] == "ping":
                    reply["result"] = {}
                else:
                    reply["error"] = {"code": -32601, "message": "not supported"}
                await self.send(reply)
                continue
            if msg.get("id") != rid:
                continue
            if "error" in msg:
                raise _rpc_error(msg, self.d)
            return msg.get("result")

    async def answer_after(self, msg: dict[str, Any], rid: int) -> Any:
        await self.send(msg)
        return await self.answer(rid)

    def exit_line(self) -> str:
        tail = bytes(self.stderr).decode("utf-8", "replace").strip().splitlines()
        last = tail[-1] if tail else ""
        return f"the server exited before it answered{': ' + last if last else ''}"


def _kill(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


async def _probe_stdio(d: ServerDef, timeout: float, cap: int) -> list[dict[str, Any]]:
    if d.command is None or not os.path.isabs(d.command):
        raise _fail("the server's command is not an absolute path", d)
    try:
        proc = await asyncio.create_subprocess_exec(
            d.command,
            *d.args,
            cwd=FIXED_CWD,
            env=scrubbed_env(d.env),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=cap,
        )
    except OSError as exc:
        raise _fail(f"the server could not start ({exc.strerror or exc})", d) from exc
    io = _Stdio(proc, cap, d)
    drain = asyncio.create_task(io.drain_stderr())
    try:
        async with asyncio.timeout(timeout):
            await io.answer_after(_request(1, "initialize", _init_params()), 1)
            await io.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            tools: list[dict[str, Any]] = []
            cursor: str | None = None
            for page in range(MAX_PAGES):
                params = {"cursor": cursor} if cursor else {}
                result = await io.answer_after(
                    _request(2 + page, "tools/list", params), 2 + page
                )
                got, cursor = _tools(result, d)
                _add(tools, got, d)
                if cursor is None:
                    return tools
            raise _fail("the server's tool list did not end", d)
    except TimeoutError as exc:
        raise _fail(f"the server did not answer within {timeout:g} s", d) from exc
    except (BrokenPipeError, ConnectionResetError) as exc:
        raise _fail(io.exit_line(), d) from exc
    finally:
        _kill(proc)
        drain.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(proc.wait(), 5)


# --- http -----------------------------------------------------------------------


def _sse_messages(text: str) -> list[Any]:
    out, data = [], []
    for line in [*text.splitlines(), ""]:
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line and data:
            with contextlib.suppress(ValueError):
                out.append(json.loads("\n".join(data)))
            data = []
    return out


async def _post(
    client: httpx.AsyncClient,
    d: ServerDef,
    headers: dict[str, str],
    msg: dict[str, Any],
    cap: int,
) -> tuple[httpx.Response, Any]:
    assert d.url is not None
    try:
        async with client.stream("POST", d.url, json=msg, headers=headers) as resp:
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > cap:
                    raise _fail("the server answered more than the probe reads", d)
    except httpx.HTTPError as exc:
        raise _fail(
            f"the server could not be reached ({type(exc).__name__})", d
        ) from exc
    if resp.status_code == 401:
        if resp.headers.get("www-authenticate"):
            raise _fail(OAUTH, d)
        raise _fail("the server refused the credentials (HTTP 401)", d)
    if resp.status_code >= 400:
        raise _fail(f"the server answered HTTP {resp.status_code}", d)
    if "id" not in msg:
        return resp, None
    text = bytes(body).decode("utf-8", "replace")
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        candidates = _sse_messages(text)
    else:
        try:
            candidates = [json.loads(text)]
        except ValueError as exc:
            raise _fail("the server's answer is not JSON", d) from exc
    for m in candidates:
        if isinstance(m, dict) and m.get("id") == msg["id"]:
            if "error" in m:
                raise _rpc_error(m, d)
            return resp, m.get("result")
    raise _fail("the server's answer has no reply to the probe", d)


async def _probe_http(
    d: ServerDef, timeout: float, cap: int, transport: httpx.AsyncBaseTransport | None
) -> list[dict[str, Any]]:
    headers = {
        **d.headers,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": PROTOCOL,
    }
    try:
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(
                transport=transport, timeout=timeout, follow_redirects=False
            ) as client,
        ):
            resp, _ = await _post(
                client, d, headers, _request(1, "initialize", _init_params()), cap
            )
            session = resp.headers.get("mcp-session-id")
            if session:
                headers["Mcp-Session-Id"] = session
            note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            await _post(client, d, headers, note, cap)
            tools: list[dict[str, Any]] = []
            cursor: str | None = None
            for page in range(MAX_PAGES):
                params = {"cursor": cursor} if cursor else {}
                msg = _request(2 + page, "tools/list", params)
                _, result = await _post(client, d, headers, msg, cap)
                got, cursor = _tools(result, d)
                _add(tools, got, d)
                if cursor is None:
                    return tools
            raise _fail("the server's tool list did not end", d)
    except TimeoutError as exc:
        raise _fail(f"the server did not answer within {timeout:g} s", d) from exc


async def probe(
    d: ServerDef,
    *,
    timeout: float = TIMEOUT,
    cap: int = CAP,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """The server's tools as `[{name, read_only}]` (at most MAX_TOOLS);
    ProbeError with one safe line otherwise."""
    if d.transport == "stdio":
        return await _probe_stdio(d, timeout, cap)
    return await _probe_http(d, timeout, cap, transport)


# end 049 Task 3
