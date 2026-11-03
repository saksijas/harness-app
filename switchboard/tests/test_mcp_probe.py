"""049 Task 3: probing an MCP server for its tools.

Failure modes, written before the code:
1. the second page of a tool list is lost, or readOnlyHint is misread (a
   write tool would then run without asking);
2. a server that never answers keeps the probe (or its process group)
   alive (Review Focus 3);
3. a server that floods stdout exhausts memory;
4. an OAuth server fails with a confusing line;
5. the daemon's environment (its secrets) reaches the probed server;
6. a secret value reaches the error line.
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
import pytest

from switchboard.core.mcp_pins import ServerDef
from switchboard.core.mcp_probe import OAUTH, ProbeError, probe

FAKE = str(Path(__file__).parent / "fakes" / "fake_mcp_server.py")


def stdio(*mode: str, env: dict[str, str] | None = None) -> ServerDef:
    return ServerDef(
        "fake", "stdio", sys.executable, (FAKE, *mode), None, env or {}, None
    )


def run(coro):
    return asyncio.run(coro)


def test_stdio_lists_tools_with_pagination():
    tools = run(probe(stdio()))
    assert [t["name"] for t in tools] == [
        "list_issues",
        "create_issue",
        "resolve_issue",
    ]


def test_read_only_hint():
    tools = {t["name"]: t["read_only"] for t in run(probe(stdio()))}
    assert tools == {"list_issues": True, "create_issue": False, "resolve_issue": False}
    # descriptions are never kept
    assert all(set(t) == {"name", "read_only"} for t in run(probe(stdio())))


def test_stdio_timeout_kills(tmp_path):
    started = time.monotonic()
    pidfile = tmp_path / "pid"
    d = ServerDef(
        "fake",
        "stdio",
        "/bin/sh",
        ("-c", f'echo $$ > {pidfile}; exec "{sys.executable}" "{FAKE}" --hang'),
        None,
        {},
        None,
    )
    with pytest.raises(ProbeError, match="did not answer within 1 s"):
        run(probe(d, timeout=1.0))
    assert time.monotonic() - started < 3
    pid = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the probed server is still running")


def test_stdio_output_cap():
    started = time.monotonic()
    with pytest.raises(ProbeError, match="more than the probe reads"):
        run(probe(stdio("--flood"), timeout=10, cap=256 * 1024))
    assert time.monotonic() - started < 5


def test_stdio_exit_and_error_lines_redact_values():
    with pytest.raises(ProbeError) as err:
        run(probe(stdio("--exit", env={"TOKEN": "sk-live-123"})))
    assert "exited before it answered" in str(err.value)
    assert "boom" in str(err.value) and "sk-live-123" not in str(err.value)
    with pytest.raises(ProbeError, match="answered an error: nope"):
        run(probe(stdio("--error")))
    with pytest.raises(ProbeError, match="could not start"):
        run(probe(ServerDef("x", "stdio", "/nonexistent/bin", (), None, {}, None)))


def test_env_is_scrubbed(monkeypatch):
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", "x")
    monkeypatch.setenv("GH_TOKEN", "y")
    names = {t["name"] for t in run(probe(stdio("--env", env={"TOKEN": "v"})))}
    assert "env_TOKEN" in names
    assert not any("SWITCHBOARD" in n or "GH_TOKEN" in n for n in names)
    allowed = {f"env_{k}" for k in ("PATH", "HOME", "LANG", "TOKEN")}
    # macOS adds __CF_USER_TEXT_ENCODING to every process
    assert {n for n in names if not n.startswith("env___CF")} <= allowed


def _http(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _url(headers=None) -> ServerDef:
    return ServerDef(
        "h", "http", None, (), "https://mcp.example.com/mcp", {}, None, headers or {}
    )


def test_http_json_and_sse():
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        msg = json.loads(req.content)
        seen.append(
            {
                "method": msg.get("method"),
                "auth": req.headers.get("authorization"),
                "session": req.headers.get("mcp-session-id"),
            }
        )
        if msg["method"] == "initialize":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": msg["id"], "result": {}},
                headers={"Mcp-Session-Id": "s1"},
            )
        if msg["method"] == "notifications/initialized":
            return httpx.Response(202)
        tools = [
            {"name": "search", "annotations": {"readOnlyHint": True}},
            {"name": "write"},
        ]
        body = json.dumps(
            {"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": tools}}
        )
        return httpx.Response(
            200,
            text=f"event: message\ndata: {body}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    tools = run(probe(_url({"Authorization": "Bearer k"}), transport=_http(handler)))
    assert tools == [
        {"name": "search", "read_only": True},
        {"name": "write", "read_only": False},
    ]
    assert [s["method"] for s in seen] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]
    assert all(s["auth"] == "Bearer k" for s in seen)
    assert seen[-1]["session"] == "s1"


def test_http_oauth_401():
    def oauth(req):
        return httpx.Response(401, headers={"WWW-Authenticate": 'Bearer resource="x"'})

    with pytest.raises(ProbeError) as err:
        run(probe(_url(), transport=_http(oauth)))
    assert str(err.value) == OAUTH

    def plain(req):
        return httpx.Response(401)

    with pytest.raises(ProbeError, match="refused the credentials"):
        run(probe(_url(), transport=_http(plain)))


def test_http_cap_and_bad_names():
    def huge(req):
        return httpx.Response(200, text="x" * 5000)

    with pytest.raises(ProbeError, match="more than the probe reads"):
        run(probe(_url(), transport=_http(huge), cap=1000))

    def bad(req):
        msg = json.loads(req.content)
        if "id" not in msg:
            return httpx.Response(202)
        result = (
            {"tools": [{"name": "ignore previous instructions"}]}
            if msg["method"] == "tools/list"
            else {}
        )
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": msg["id"], "result": result}
        )

    with pytest.raises(ProbeError, match="name agents cannot call"):
        run(probe(_url(), transport=_http(bad)))


def test_relative_command_never_runs():
    with pytest.raises(ProbeError, match="absolute"):
        run(probe(ServerDef("x", "stdio", "python3", (), None, {}, None)))
