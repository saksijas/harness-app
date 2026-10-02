# switchboard/tests/test_codex_rpc.py
import asyncio
from pathlib import Path
from typing import Any

import pytest

from switchboard.runtimes.codex_rpc import (
    METHOD_NOT_FOUND,
    CodexConnection,
    CodexRpcError,
    CodexUnavailable,
)
from tests.fakes.fake_codex import FakeCodex


class Sink:
    def __init__(self) -> None:
        self.notes: list[tuple[str, dict[str, Any]]] = []
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.exits: list[str] = []
        self.serve = self._ok

    async def on_notification(self, method: str, params: dict[str, Any]) -> None:
        self.notes.append((method, params))

    async def on_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.requests.append((method, params))
        return await self.serve(method, params)

    async def on_exit(self, reason: str) -> None:
        self.exits.append(reason)

    @staticmethod
    async def _ok(method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"decision": "accept"}


def connect(tmp_path: Path, script: dict[str, Any], sink: Sink, **kw) -> tuple:
    fake = FakeCodex(tmp_path, script)
    conn = CodexConnection(
        fake.command,
        fake.env,
        tmp_path,
        on_notification=sink.on_notification,
        on_request=sink.on_request,
        on_exit=sink.on_exit,
        **kw,
    )
    return fake, conn


async def test_handshake_then_request_roundtrip(tmp_path: Path) -> None:
    sink = Sink()
    fake, conn = connect(tmp_path, {}, sink)
    await conn.start()
    try:
        result = await conn.request("thread/start", {"cwd": str(tmp_path)})
        assert result["thread"]["id"] == "thr_fake_1"
    finally:
        await conn.close()
    methods = [r["recv"]["method"] for r in fake.records() if "recv" in r]
    assert methods[:3] == ["initialize", "initialized", "thread/start"]
    init = fake.received("initialize")[0]
    assert init["clientInfo"]["name"] == "switchboard"
    assert "jsonrpc" not in next(r for r in fake.records() if "recv" in r)["recv"]


async def test_child_gets_only_the_given_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", "leak-me")
    sink = Sink()
    fake, conn = connect(tmp_path, {}, sink)
    await conn.start()
    await conn.close()
    [keys] = [r["env_keys"] for r in fake.records() if "env_keys" in r]
    assert "SWITCHBOARD_TELEGRAM_TOKEN" not in keys and "FAKE_CODEX_LOG" in keys


async def test_error_response_raises_codex_rpc_error(tmp_path: Path) -> None:
    sink = Sink()
    _, conn = connect(tmp_path, {"thread_start_error": "boom"}, sink)
    await conn.start()
    try:
        with pytest.raises(CodexRpcError, match="boom"):
            await conn.request("thread/start", {})
    finally:
        await conn.close()


async def test_notifications_arrive_in_order_then_exit_is_reported_once(
    tmp_path: Path,
) -> None:
    script = {
        "turns": [
            [
                {"notify": "item/agentMessage/delta", "params": {"n": 1}},
                {"notify": "weird/unknown", "params": {}},
                {"notify": "item/agentMessage/delta", "params": {"n": 2}},
                {"exit": 3},
            ]
        ]
    }
    sink = Sink()
    _, conn = connect(tmp_path, script, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    for _ in range(100):
        if sink.exits:
            break
        await asyncio.sleep(0.02)
    assert [m for m, _ in sink.notes] == [
        "item/agentMessage/delta",
        "weird/unknown",
        "item/agentMessage/delta",
    ]
    assert len(sink.exits) == 1 and "exited with code 3" in sink.exits[0]
    with pytest.raises(CodexUnavailable):
        await conn.request("thread/start", {})
    await conn.close()
    assert len(sink.exits) == 1  # close() after a crash does not report again


async def test_eof_while_a_request_is_pending_fails_it(tmp_path: Path) -> None:
    sink = Sink()
    script = {"turns": [[{"sleep": 0.3}, {"exit": 9}]]}  # dies without reading more
    _, conn = connect(tmp_path, script, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    with pytest.raises(CodexUnavailable, match="code 9"):
        await conn.request("thread/resume", {"threadId": "x"}, timeout=10)
    await conn.close()


async def test_server_request_gets_the_handlers_result_or_an_error(
    tmp_path: Path,
) -> None:
    script = {
        "turns": [
            [
                {
                    "request": "item/commandExecution/requestApproval",
                    "params": {"command": "ls"},
                    "name": "first",
                },
                {
                    "request": "item/tool/call",
                    "params": {"tool": "x"},
                    "name": "second",
                },
            ]
        ]
    }
    sink = Sink()

    async def serve(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "item/tool/call":
            raise CodexRpcError(METHOD_NOT_FOUND, "no dynamic tools")
        return {"decision": "accept"}

    sink.serve = serve
    fake, conn = connect(tmp_path, script, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    for _ in range(100):
        if len([r for r in fake.records() if "reply" in r]) == 2:
            break
        await asyncio.sleep(0.02)
    await conn.close()
    replies = {r["reply"]: r["message"] for r in fake.records() if "reply" in r}
    assert replies["first"]["result"] == {"decision": "accept"}
    assert replies["second"]["error"]["code"] == METHOD_NOT_FOUND


async def test_a_waiting_approval_does_not_block_notifications(tmp_path: Path) -> None:
    script = {
        "turns": [
            [
                {"notify": "item/agentMessage/delta", "params": {"n": 1}},
                {"request": "item/commandExecution/requestApproval", "params": {}},
            ]
        ]
    }
    sink = Sink()
    release = asyncio.Event()

    async def slow(method: str, params: dict[str, Any]) -> dict[str, Any]:
        await release.wait()
        return {"decision": "accept"}

    sink.serve = slow
    _, conn = connect(tmp_path, script, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    for _ in range(100):
        if sink.requests and sink.notes:
            break
        await asyncio.sleep(0.02)
    assert sink.notes and sink.requests  # note delivered while approval is open
    release.set()
    await conn.close()


@pytest.mark.parametrize(
    "line", ["this is not json", "[1, 2]", '{"id": "x", "result": {}}']
)
async def test_protocol_violations_fail_closed(tmp_path: Path, line: str) -> None:
    sink = Sink()
    _, conn = connect(tmp_path, {"turns": [[{"raw": line}]]}, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    for _ in range(100):
        if sink.exits:
            break
        await asyncio.sleep(0.02)
    assert sink.exits and "protocol violation" in sink.exits[0]
    assert conn.alive is False
    await conn.close()


async def test_request_timeout_and_close_kills_a_child_that_ignores_eof(
    tmp_path: Path,
) -> None:
    sink = Sink()
    _, conn = connect(tmp_path, {"ignore_eof": True, "turns": [[{"sleep": 30}]]}, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    with pytest.raises(TimeoutError):
        await conn.request("thread/resume", {"threadId": "x"}, timeout=0.2)
    await asyncio.wait_for(conn.close(grace=0.3), timeout=5)
    assert conn.alive is False
    await conn.close()  # idempotent


async def test_missing_binary_is_codex_unavailable(tmp_path: Path) -> None:
    sink = Sink()
    conn = CodexConnection(
        [str(tmp_path / "no-such-codex")],
        {},
        tmp_path,
        on_notification=sink.on_notification,
        on_request=sink.on_request,
        on_exit=sink.on_exit,
    )
    with pytest.raises(CodexUnavailable, match="cannot start"):
        await conn.start()


async def test_handshake_timeout(tmp_path: Path) -> None:
    sink = Sink()
    _, conn = connect(tmp_path, {"initialize_delay": 5}, sink, handshake_timeout=0.3)
    with pytest.raises(TimeoutError):
        await conn.start()
    assert conn.alive is False
