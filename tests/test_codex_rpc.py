"""Verify the restartable Codex App Server JSON-RPC client."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_rpc import (
    CodexRequestFailed,
    CodexRpcClient,
    CodexTimeout,
    CodexUnavailable,
    RpcNotification,
    app_server_command,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.processes import ProcessRegistry

_SERVER_SCRIPT = '''
import json
import os
import sys
import threading
import time

rules_path, received_path, control_path = sys.argv[1:4]
open(control_path, "w", encoding="utf-8").close()
with open(rules_path, encoding="utf-8") as handle:
    rules = [json.loads(line) for line in handle if line.strip()]
received = open(received_path, "a", encoding="utf-8", buffering=1)
out_lock = threading.Lock()


def emit_raw(text):
    with out_lock:
        sys.stdout.write(text + "\\n")
        sys.stdout.flush()


def emit(message):
    emit_raw(json.dumps(message, separators=(",", ":")))


def watch_control():
    while True:
        try:
            with open(control_path, encoding="utf-8") as handle:
                text = handle.read().strip()
        except FileNotFoundError:
            text = ""
        if text.startswith("exit "):
            os._exit(int(text.split()[1]))
        time.sleep(0.005)


threading.Thread(target=watch_control, daemon=True).start()
responders = []


def matches(rule, message):
    if rule.get("method") != message.get("method"):
        return False
    expected = rule.get("match")
    if expected:
        params = message.get("params") or {}
        return all(params.get(key) == value for key, value in expected.items())
    return True


def respond(rule, message):
    if rule.get("delay"):
        time.sleep(rule["delay"])
    for index in range(rule.get("notify_count", 0)):
        emit({"method": "fake/notice", "params": {"index": index}})
    for notice in rule.get("notify", []):
        emit(notice)
    if rule.get("raw") is not None:
        emit_raw(rule["raw"])
        return
    if rule.get("oversized"):
        emit_raw("x" * rule["oversized"])
        return
    if rule.get("silent"):
        return
    if rule.get("error") is not None:
        emit({"id": message["id"], "error": rule["error"]})
        return
    emit({"id": message["id"], "result": rule.get("result", {})})


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    received.write(line + "\\n")
    message = json.loads(line)
    if "method" not in message:
        continue
    if message.get("method") == "initialize" and not any(
        matches(item, message) for item in rules
    ):
        emit(
            {
                "id": message["id"],
                "result": {
                    "codexHome": "/tmp/codex-home",
                    "platformFamily": "unix",
                    "platformOs": "macos",
                    "userAgent": "fake-codex",
                },
            }
        )
        continue
    if "id" not in message:
        continue
    rule = next((item for item in rules if matches(item, message)), None)
    if rule is None:
        params = message.get("params") or {}
        if message["method"] == "thread/read":
            result = {"thread": {"id": params.get("threadId")}}
        else:
            result = {}
        emit({"id": message["id"], "result": result})
        continue
    worker = threading.Thread(target=respond, args=(rule, message), daemon=True)
    responders.append(worker)
    worker.start()

for worker in responders:
    worker.join(timeout=2)
'''


class FakeCodexServer:
    """Scripted App Server child driven by JSONL rules."""

    def __init__(self, root: Path) -> None:
        self._script = root / "fake_codex_server.py"
        self._rules = root / "rules.jsonl"
        self._received = root / "received.jsonl"
        self._control = root / "control.txt"
        self._script.write_text(_SERVER_SCRIPT, encoding="utf-8")
        fixture = Path(__file__).parent / "fixtures" / "codex_rpc.jsonl"
        self._rules.write_text(fixture.read_text(encoding="utf-8"), encoding="utf-8")

    @property
    def command(self) -> list[str]:
        """Return the argv used to launch the fake server."""

        return [
            sys.executable,
            str(self._script),
            str(self._rules),
            str(self._received),
            str(self._control),
        ]

    def add_rule(self, rule: dict[str, Any]) -> None:
        """Prepend one behavior rule so it wins over fixture defaults."""

        existing = self._rules.read_text(encoding="utf-8")
        self._rules.write_text(json.dumps(rule) + "\n" + existing, encoding="utf-8")

    def exit(self, code: int) -> None:
        """Ask the running fake server to exit with the given code."""

        self._control.write_text(f"exit {code}\n", encoding="utf-8")

    @property
    def received(self) -> list[dict[str, Any]]:
        """Return messages the server has received once the file is stable."""

        return self._settled(minimum=0)

    def wait_received(self, minimum: int) -> list[dict[str, Any]]:
        """Wait for at least the given message count, then settle."""

        return self._settled(minimum=minimum)

    def _settled(self, minimum: int) -> list[dict[str, Any]]:
        deadline = time.monotonic() + 5.0
        previous = -1
        stable = 0
        lines: list[str] = []
        while time.monotonic() < deadline:
            if self._received.exists():
                text = self._received.read_text(encoding="utf-8")
                lines = text.splitlines()
            if len(lines) == previous and len(lines) >= minimum:
                stable += 1
                if stable >= 3:
                    break
            else:
                stable = 0
            previous = len(lines)
            time.sleep(0.02)
        return [json.loads(line) for line in lines]


@pytest.fixture
def fake_server(tmp_path: Path) -> FakeCodexServer:
    return FakeCodexServer(tmp_path)


async def started_client(
    fake_server: FakeCodexServer, **kwargs: Any
) -> CodexRpcClient:
    client = CodexRpcClient(fake_server.command, **kwargs)
    await client.start()
    return client


@pytest.mark.asyncio
async def test_initializes_before_other_requests(
    fake_server: FakeCodexServer,
) -> None:
    client = CodexRpcClient(fake_server.command)
    await client.start()
    try:
        assert fake_server.wait_received(2)[:2] == [
            {
                "method": "initialize",
                "id": 1,
                "params": {
                    "clientInfo": {
                        "name": "hermes_orchestrator",
                        "title": "Harness",
                        "version": "0.1.0",
                    }
                },
            },
            {"method": "initialized", "params": {}},
        ]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_matches_out_of_order_responses_by_id(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "thread/read",
            "match": {"threadId": "a"},
            "delay": 0.2,
            "result": {"thread": {"id": "a"}},
        }
    )
    client = await started_client(fake_server)
    try:
        first, second = await asyncio.gather(
            client.request("thread/read", {"threadId": "a"}, 5),
            client.request("thread/read", {"threadId": "b"}, 5),
        )
        assert first["thread"]["id"] == "a"
        assert second["thread"]["id"] == "b"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_child_exit_fails_pending_requests(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule({"method": "thread/read", "silent": True})
    client = await started_client(fake_server)
    try:
        pending = asyncio.create_task(
            client.request("thread/read", {"threadId": "a"}, 5)
        )
        await asyncio.sleep(0.05)
        fake_server.exit(12)
        with pytest.raises(CodexUnavailable, match="exit code 12"):
            await pending
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_request_after_crash_is_unavailable(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule({"method": "thread/read", "silent": True})
    client = await started_client(fake_server)
    try:
        pending = asyncio.create_task(
            client.request("thread/read", {"threadId": "a"}, 5)
        )
        await asyncio.sleep(0.05)
        fake_server.exit(3)
        with pytest.raises(CodexUnavailable):
            await pending
        with pytest.raises(CodexUnavailable, match="exit code 3"):
            await client.request("thread/read", {"threadId": "b"}, 5)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_restart_after_crash_performs_fresh_handshake(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {"method": "thread/read", "match": {"threadId": "a"}, "silent": True}
    )
    client = await started_client(fake_server)
    try:
        pending = asyncio.create_task(
            client.request("thread/read", {"threadId": "a"}, 5)
        )
        await asyncio.sleep(0.05)
        fake_server.exit(9)
        with pytest.raises(CodexUnavailable):
            await pending
        await client.start()
        result = await client.request("thread/read", {"threadId": "b"}, 5)
        assert result["thread"]["id"] == "b"
        restarted = fake_server.received[-3:]
        assert restarted[0]["method"] == "initialize"
        assert restarted[0]["id"] == 1
        assert restarted[1] == {"method": "initialized", "params": {}}
        assert restarted[2]["method"] == "thread/read"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_malformed_json_line_fails_closed(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule({"method": "thread/read", "raw": "this is not json"})
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="malformed"):
            await client.request("thread/read", {"threadId": "a"}, 5)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_accepts_a_large_persistent_thread_read_response(
    fake_server: FakeCodexServer,
) -> None:
    history = "x" * 100_000
    fake_server.add_rule(
        {
            "method": "thread/read",
            "result": {"thread": {"id": "merger", "history": history}},
        }
    )
    client = await started_client(fake_server)
    try:
        result = await client.request("thread/read", {"threadId": "merger"}, 5)
        assert result == {"thread": {"id": "merger", "history": history}}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_oversized_line_fails_closed(fake_server: FakeCodexServer) -> None:
    fake_server.add_rule({"method": "thread/read", "oversized": 1_100_000})
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="oversized"):
            await client.request("thread/read", {"threadId": "a"}, 5)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_request_timeout_discards_the_late_response(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "thread/read",
            "match": {"threadId": "a"},
            "delay": 0.6,
            "result": {"thread": {"id": "a"}},
        }
    )
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexTimeout, match="thread/read"):
            await client.request("thread/read", {"threadId": "a"}, 0.05)
        result = await client.request("thread/read", {"threadId": "b"}, 5)
        assert result["thread"]["id"] == "b"
        await asyncio.sleep(0.7)
        result = await client.request("thread/read", {"threadId": "c"}, 5)
        assert result["thread"]["id"] == "c"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_thread_section_methods_are_stable(
    fake_server: FakeCodexServer,
) -> None:
    client = await started_client(fake_server)
    try:
        await client.request("threadSection/list", None, 5)
        await client.request(
            "thread/section/move",
            {"sectionId": "sec_pinned", "threadId": "thr_a"},
            5,
        )
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_thread_unarchive_is_stable(
    fake_server: FakeCodexServer,
) -> None:
    """INFRA-187: recovering an archived persisted Sol task needs
    ``thread/unarchive`` accepted as a stable method, alongside
    ``thread/resume`` -- never a fallback to ``thread/start``."""

    client = await started_client(fake_server)
    try:
        await client.request(
            "thread/unarchive", {"threadId": "thr_a"}, 5
        )
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_thread_turns_and_items_list_are_stable(
    fake_server: FakeCodexServer,
) -> None:
    """INFRA-187: the paginated report read (``merger_turns.
    CodexThreadReports.latest_report``) needs ``thread/turns/list`` and
    ``thread/items/list`` accepted as stable methods -- the metadata-only
    ``thread/read`` alternative to the deprecated, oversize-prone
    ``includeTurns: True`` full-history hydration."""

    client = await started_client(fake_server)
    try:
        await client.request(
            "thread/turns/list",
            {"threadId": "thr_a", "limit": 1, "sortDirection": "desc"},
            5,
        )
        await client.request(
            "thread/items/list", {"threadId": "thr_a", "turnId": "turn-1"}, 5
        )
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_experimental_methods_are_rejected(
    fake_server: FakeCodexServer,
) -> None:
    client = await started_client(fake_server)
    try:
        with pytest.raises(ValueError, match="stable"):
            await client.request("marketplace/add", {}, 5)
        received = fake_server.wait_received(2)
        assert [message["method"] for message in received] == [
            "initialize",
            "initialized",
        ]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_child_environment_removes_openai_api_key(
    fake_server: FakeCodexServer,
) -> None:
    captured: dict[str, Any] = {}
    real_factory = asyncio.create_subprocess_exec

    async def capturing_factory(
        *command: str, **kwargs: Any
    ) -> asyncio.subprocess.Process:
        captured["env"] = kwargs.get("env")
        captured["start_new_session"] = kwargs.get("start_new_session")
        return await real_factory(*command, **kwargs)

    client = CodexRpcClient(
        fake_server.command,
        base_env={"OPENAI_API_KEY": "sk-secret", "PATH": "/usr/bin"},
        process_factory=capturing_factory,
    )
    await client.start()
    try:
        assert captured["env"] is not None
        assert "OPENAI_API_KEY" not in captured["env"]
        assert captured["env"]["PATH"] == "/usr/bin"
        assert captured["start_new_session"] is True
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_error_response_carries_sanitized_message(
    fake_server: FakeCodexServer,
) -> None:
    """INFRA-187: the server's error message is no longer dropped -- it
    is carried (sanitized) so a caller can diagnose or match on it (for
    example the archived-thread recovery in codex_merger.py), and is
    retained only for explicit predicates such as archived recovery;
    exception rendering must not disclose provider-controlled detail."""

    fake_server.add_rule(
        {
            "method": "thread/read",
            "error": {"code": -32000, "message": "plain detail"},
        }
    )
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexRequestFailed, match="-32000") as info:
            await client.request("thread/read", {"threadId": "a"}, 5)
        error = info.value
        assert error.method == "thread/read"
        assert error.code == -32000
        assert error.message == "plain detail"
        assert str(error) == "thread/read failed with Codex error code -32000"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_error_response_without_message_omits_colon(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {"method": "thread/read", "error": {"code": -32000}}
    )
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexRequestFailed, match="-32000") as info:
            await client.request("thread/read", {"threadId": "a"}, 5)
        error = info.value
        assert error.message is None
        assert str(error) == "thread/read failed with Codex error code -32000"
    finally:
        await client.close()


def test_error_message_is_sanitized_to_one_bounded_line() -> None:
    """A multiline, whitespace-noisy, over-length message becomes one
    line no longer than 240 characters; absolute filesystem paths inside
    it are local and left untouched -- nothing else is transformed."""

    raw = "line one\nline two\t\twith\r\nwhitespace" + ("x" * 300)
    error = CodexRequestFailed("thread/resume", -32600, raw)

    assert error.message is not None
    assert "\n" not in error.message
    assert "\t" not in error.message
    assert len(error.message) == 240
    assert error.message.startswith("line one line two with whitespace")
    assert str(error) == "thread/resume failed with Codex error code -32600"


def test_error_message_with_absolute_path_is_left_as_is() -> None:
    path = "/Users/operator/.codex/sessions/01a05ceb-thread.jsonl"
    error = CodexRequestFailed(
        "thread/resume", -32600, f"could not read session file {path}"
    )

    assert error.message == f"could not read session file {path}"


@pytest.mark.asyncio
async def test_notifications_are_streamed_in_order(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "thread/read",
            "notify": [
                {"method": "turn/started", "params": {"turnId": "t1"}},
                {"method": "item/completed", "params": {"itemId": "i1"}},
            ],
            "result": {"thread": {"id": "a"}},
        }
    )
    client = await started_client(fake_server)
    try:
        await client.request("thread/read", {"threadId": "a"}, 5)
        stream = client.notifications()
        first = await asyncio.wait_for(anext(stream), 2)
        second = await asyncio.wait_for(anext(stream), 2)
        assert first == RpcNotification(
            method="turn/started", params={"turnId": "t1"}
        )
        assert second == RpcNotification(
            method="item/completed", params={"itemId": "i1"}
        )
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_notification_queue_is_bounded_dropping_oldest(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {"method": "thread/read", "notify_count": 10, "result": {}}
    )
    client = await started_client(fake_server, notification_limit=4)
    try:
        await client.request("thread/read", {"threadId": "a"}, 5)
        assert client.dropped_notifications == 6
        stream = client.notifications()
        kept = [await asyncio.wait_for(anext(stream), 2) for _ in range(4)]
        assert [note.params["index"] for note in kept] == [6, 7, 8, 9]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_close_fails_pending_and_stops_the_child(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule({"method": "thread/read", "silent": True})
    client = await started_client(fake_server, termination_timeout=0.2)
    pending = asyncio.create_task(
        client.request("thread/read", {"threadId": "a"}, 30)
    )
    await asyncio.sleep(0.05)
    await client.close()
    with pytest.raises(CodexUnavailable, match="closed"):
        await pending
    with pytest.raises(CodexUnavailable, match="closed"):
        await client.request("thread/read", {"threadId": "b"}, 5)
    await client.close()


@pytest.mark.asyncio
async def test_notifications_stream_ends_after_close(
    fake_server: FakeCodexServer,
) -> None:
    client = await started_client(fake_server)
    stream = client.notifications()
    await client.close()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(stream), 2)


@pytest.mark.asyncio
async def test_read_account_redacts_the_email(
    fake_server: FakeCodexServer,
) -> None:
    client = await started_client(fake_server)
    try:
        account = await client.read_account()
        assert account.account_type == "chatgpt"
        assert account.plan_type == "pro"
        assert account.requires_openai_auth is False
        assert account.is_chatgpt is True
        assert not hasattr(account, "email")
        assert "merger@example.com" not in repr(account)
        read = next(
            message
            for message in fake_server.received
            if message.get("method") == "account/read"
        )
        assert read["params"] == {"refreshToken": False}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_read_account_handles_missing_account(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "account/read",
            "result": {"account": None, "requiresOpenaiAuth": True},
        }
    )
    client = await started_client(fake_server)
    try:
        account = await client.read_account()
        assert account.account_type is None
        assert account.plan_type is None
        assert account.requires_openai_auth is True
        assert account.is_chatgpt is False
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_read_rate_limits_parses_the_primary_window(
    fake_server: FakeCodexServer,
) -> None:
    client = await started_client(fake_server)
    try:
        limits = await client.read_rate_limits()
        assert limits.primary_used_percent == 25
        assert limits.secondary_used_percent == 10
        assert limits.primary_resets_at == 1767225600
        assert limits.reached is False
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_reached_rate_limit_is_reported(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "account/rateLimits/read",
            "result": {
                "rateLimits": {
                    "primary": {"usedPercent": 100},
                    "rateLimitReachedType": "rate_limit_reached",
                }
            },
        }
    )
    client = await started_client(fake_server)
    try:
        limits = await client.read_rate_limits()
        assert limits.primary_used_percent == 100
        assert limits.secondary_used_percent is None
        assert limits.reached is True
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_interrupt_targets_the_exact_turn(
    fake_server: FakeCodexServer,
) -> None:
    client = await started_client(fake_server)
    try:
        await client.interrupt("thr_demo", "turn_7")
        interrupt = next(
            message
            for message in fake_server.received
            if message.get("method") == "turn/interrupt"
        )
        assert interrupt["params"] == {"threadId": "thr_demo", "turnId": "turn_7"}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_non_integer_response_id_fails_closed(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {"method": "thread/read", "raw": '{"id": [1], "result": {}}'}
    )
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="unprocessable"):
            await client.request("thread/read", {"threadId": "a"}, 5)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_boolean_response_id_cannot_complete_handshake(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "initialize",
            "raw": '{"id": true, "result": {"userAgent": "fake-codex"}}',
        }
    )
    client = CodexRpcClient(fake_server.command)
    with pytest.raises(CodexUnavailable, match="unprocessable"):
        await client.start()
    with pytest.raises(CodexUnavailable, match="unprocessable"):
        await client.request("thread/read", {"threadId": "a"}, 5)


@pytest.mark.asyncio
async def test_boolean_response_id_fails_closed(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {"method": "thread/read", "raw": '{"id": true, "result": {}}'}
    )
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="unprocessable"):
            await client.request("thread/read", {"threadId": "a"}, 30)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_response_without_result_or_error_fails_closed(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule({"method": "thread/read", "raw": '{"id": 2}'})
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="unprocessable"):
            await client.request("thread/read", {"threadId": "a"}, 30)
        with pytest.raises(CodexUnavailable, match="unprocessable"):
            await client.request("thread/read", {"threadId": "b"}, 5)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_response_with_result_and_error_fails_closed(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "thread/read",
            "raw": '{"id": 2, "result": {}, "error": {"code": -1}}',
        }
    )
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="unprocessable"):
            await client.request("thread/read", {"threadId": "a"}, 30)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_non_object_result_fails_closed(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {"method": "thread/read", "raw": '{"id": 2, "result": "ok"}'}
    )
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="unprocessable"):
            await client.request("thread/read", {"threadId": "a"}, 30)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_non_object_error_fails_closed(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {"method": "thread/read", "raw": '{"id": 2, "error": "denied"}'}
    )
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="unprocessable"):
            await client.request("thread/read", {"threadId": "a"}, 30)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_empty_envelope_fails_closed_until_restart(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "thread/read",
            "match": {"threadId": "a"},
            "notify": [{}],
            "result": {"thread": {"id": "a"}},
        }
    )
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="unprocessable"):
            await client.request("thread/read", {"threadId": "a"}, 30)
        with pytest.raises(CodexUnavailable, match="unprocessable"):
            await client.request("thread/read", {"threadId": "b"}, 5)
        await client.start()
        result = await client.request("thread/read", {"threadId": "c"}, 5)
        assert result["thread"]["id"] == "c"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_non_object_top_level_message_fails_closed(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule({"method": "thread/read", "raw": "[]"})
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="unprocessable"):
            await client.request("thread/read", {"threadId": "a"}, 30)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_non_object_notification_params_fails_closed(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "thread/read",
            "notify": [{"method": "turn/started", "params": None}],
            "result": {"thread": {"id": "a"}},
        }
    )
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="unprocessable"):
            await client.request("thread/read", {"threadId": "a"}, 30)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_empty_result_object_is_reported_as_success(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {"method": "thread/read", "raw": '{"id": 2, "result": {}}'}
    )
    client = await started_client(fake_server)
    try:
        result = await client.request("thread/read", {"threadId": "a"}, 5)
        assert result == {}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_notification_without_params_is_preserved(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "thread/read",
            "notify": [{"method": "turn/started"}],
            "result": {"thread": {"id": "a"}},
        }
    )
    client = await started_client(fake_server)
    try:
        await client.request("thread/read", {"threadId": "a"}, 5)
        stream = client.notifications()
        note = await asyncio.wait_for(anext(stream), 2)
        assert note == RpcNotification(method="turn/started", params={})
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_restart_after_protocol_violation(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {"method": "thread/read", "match": {"threadId": "a"}, "oversized": 1_100_000}
    )
    client = await started_client(fake_server)
    try:
        with pytest.raises(CodexUnavailable, match="oversized"):
            await client.request("thread/read", {"threadId": "a"}, 5)
        await client.start()
        result = await client.request("thread/read", {"threadId": "b"}, 5)
        assert result["thread"]["id"] == "b"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_restart_after_close_performs_fresh_handshake(
    fake_server: FakeCodexServer,
) -> None:
    client = await started_client(fake_server)
    await client.close()
    await client.start()
    try:
        result = await client.request("thread/read", {"threadId": "b"}, 5)
        assert result["thread"]["id"] == "b"
        restarted = fake_server.received[-3:]
        assert restarted[0]["method"] == "initialize"
        assert restarted[0]["id"] == 1
        assert restarted[1] == {"method": "initialized", "params": {}}
        assert restarted[2]["method"] == "thread/read"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_start_while_running_is_rejected(
    fake_server: FakeCodexServer,
) -> None:
    client = await started_client(fake_server)
    try:
        with pytest.raises(RuntimeError, match="already running"):
            await client.start()
        result = await client.request("thread/read", {"threadId": "a"}, 5)
        assert result["thread"]["id"] == "a"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_server_initiated_request_is_refused(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "thread/read",
            "notify": [{"id": 99, "method": "server/ping", "params": {}}],
            "result": {"thread": {"id": "a"}},
        }
    )
    client = await started_client(fake_server)
    try:
        result = await client.request("thread/read", {"threadId": "a"}, 5)
        assert result["thread"]["id"] == "a"
        reply = next(
            message
            for message in fake_server.wait_received(4)
            if "error" in message
        )
        assert reply["id"] == 99
        assert reply["error"]["code"] == -32601
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_close_sentinel_survives_late_notifications(
    fake_server: FakeCodexServer,
) -> None:
    fake_server.add_rule(
        {
            "method": "thread/read",
            "delay": 0.2,
            "notify_count": 5,
            "silent": True,
        }
    )
    client = await started_client(fake_server, notification_limit=2)
    pending = asyncio.create_task(
        client.request("thread/read", {"threadId": "a"}, 30)
    )
    await asyncio.sleep(0.05)
    stream = client.notifications()
    await client.close()
    with pytest.raises(CodexUnavailable, match="closed"):
        await pending
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(stream), 2)
    assert client.dropped_notifications == 0


@pytest.mark.asyncio
async def test_request_before_start_is_unavailable(
    fake_server: FakeCodexServer,
) -> None:
    client = CodexRpcClient(fake_server.command)
    with pytest.raises(CodexUnavailable, match="not started"):
        await client.request("thread/read", {"threadId": "a"}, 5)


def test_app_server_command_stays_the_stdio_launch_for_read_clients() -> None:
    assert app_server_command() == [
        "/Applications/Codex.app/Contents/Resources/codex",
        "app-server",
        "--listen",
        "stdio://",
    ]


def test_owner_control_command_relays_only_through_a_present_desktop_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # INFRA-223 (2026-09-03): a spawned ``app-server --listen stdio://``
    # owned the exact queued turn it started and interrupted it on exit.
    # Turn starts go only through the Codex desktop's own control socket
    # (proxy) when it is present; Sol corrections b4c58b13 / 9112146a:
    # when it is absent the owner path is None -- never a stdio fallback.
    import socket
    import tempfile

    import hermes_orchestrator.codex_rpc as codex_rpc
    from hermes_orchestrator.codex_rpc import owner_control_command

    short_root = Path(tempfile.mkdtemp(prefix="hcs-", dir="/tmp"))
    missing = short_root / "control" / "app-server-control.sock"
    monkeypatch.setattr(codex_rpc, "DEFAULT_CONTROL_SOCKET", missing)
    assert owner_control_command() is None
    assert owner_control_command(socket_path=str(short_root / "absent.sock")) is None

    missing.parent.mkdir()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(missing))
    try:
        assert owner_control_command() == [
            "/Applications/Codex.app/Contents/Resources/codex",
            "app-server",
            "proxy",
        ]
        assert owner_control_command(socket_path=str(missing)) == [
            "/Applications/Codex.app/Contents/Resources/codex",
            "app-server",
            "proxy",
            "--sock",
            str(missing),
        ]
    finally:
        listener.close()
        missing.unlink(missing_ok=True)
    with pytest.raises(ValueError, match="absolute"):
        owner_control_command(socket_path="relative.sock")


def test_app_server_command_refuses_path_dependent_executables() -> None:
    # A bare or relative name resolves through PATH; under cmux's
    # minimal shell environment that reproduces the observed exit-127
    # launch failure, so only validated absolute paths are accepted.
    for path_dependent in ("codex", "bin/codex", ""):
        with pytest.raises(ValueError, match="absolute"):
            app_server_command(path_dependent)


# -- INFRA-301 (Sol bdad038c): a leader that exits on its own must never
# let ``close``/``abort`` settle process-group custody while a forked
# descendant still holds the group and its stdio pipes. Local doubles
# (never the shared ``FakeCodexServer``, which cannot fork) exercise
# ``CodexRpcClient`` directly against a real registry.
# -------------------------------------------------------------------------

_FORK_AFTER_HANDSHAKE_SCRIPT = """
import json
import os
import signal
import sys
import time

def emit(message):
    sys.stdout.write(json.dumps(message) + "\\n")
    sys.stdout.flush()


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    if message.get("method") != "initialize":
        continue
    emit(
        {
            "id": message["id"],
            "result": {
                "codexHome": "/tmp/codex-home",
                "platformFamily": "unix",
                "platformOs": "macos",
                "userAgent": "fake-codex",
            },
        }
    )
    break

# The leader forks right after the handshake and exits 0 immediately
# (os._exit skips atexit) -- it is already gone by the time any
# teardown method inspects ``process.returncode``. The descendant
# inherits stdin/stdout/stderr, ignores SIGTERM, and only a group
# SIGKILL ends it.
pid = os.fork()
if pid == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(0.1)
else:
    os._exit(0)
"""

_FORK_ON_EOF_SCRIPT = """
import json
import os
import signal
import sys
import time


def emit(message):
    sys.stdout.write(json.dumps(message) + "\\n")
    sys.stdout.flush()


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    if "id" not in message:
        continue
    if message.get("method") == "initialize":
        emit(
            {
                "id": message["id"],
                "result": {
                    "codexHome": "/tmp/codex-home",
                    "platformFamily": "unix",
                    "platformOs": "macos",
                    "userAgent": "fake-codex",
                },
            }
        )
        continue
    emit({"id": message["id"], "result": {}})

# stdin hit EOF -- a graceful ``close()`` closed it. Fork a descendant
# that keeps the stdio pipes and ignores SIGTERM, then exit as leader.
pid = os.fork()
if pid == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(0.1)
else:
    os._exit(0)
"""


def _rpc_write_script(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _rpc_capturing_process_factory(
    captured: list[asyncio.subprocess.Process],
) -> Any:
    async def factory(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await asyncio.create_subprocess_exec(*args, **kwargs)
        captured.append(process)
        return process

    return factory


async def _rpc_assert_group_gone(pgid: int, *, timeout: float = 1.0) -> None:
    """Test-side allowance for the OS to finish reaping a SIGKILLed
    zombie descendant -- decoupled from production's own (shorter)
    ``_GROUP_REAP_SECONDS`` verification window; this spends bounded
    TEST time only, never production time."""

    deadline = time.monotonic() + timeout
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        if time.monotonic() >= deadline:
            pytest.fail(
                f"process group {pgid} still has a surviving member "
                f"after {timeout}s"
            )
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_abort_kills_a_descendant_left_behind_by_an_exited_leader(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        processes = ProcessRegistry(database, EventStore(database), grace_seconds=1.0)
        script = _rpc_write_script(
            tmp_path, "fork_after_handshake_a.py", _FORK_AFTER_HANDSHAKE_SCRIPT
        )
        captured: list[asyncio.subprocess.Process] = []
        client = CodexRpcClient(
            [sys.executable, str(script)],
            processes=processes,
            project_key="demo",
            process_factory=_rpc_capturing_process_factory(captured),
        )
        await client.start()
        assert len(captured) == 1
        process = captured[0]
        pid = process.pid
        # Test-side allowance only: let the leader's own exit (it forks
        # and exits 0 right after the handshake) be OBSERVED before the
        # abort, so this exercises exactly "leader already gone, group
        # still held by a descendant" rather than racing the kill
        # against the fork.
        deadline = time.monotonic() + 1.0
        while process.returncode is None and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert process.returncode == 0

        started_at = time.monotonic()
        await client.abort()
        elapsed = time.monotonic() - started_at

        assert elapsed < 1.0, elapsed
        # The leader answered ``initialize`` then forked and exited 0
        # on its own -- gone before ``abort`` ever inspected it.
        assert process.returncode == 0

        await _rpc_assert_group_gone(pid)

        lease_row = database.execute(
            "SELECT state, stop_reason, exit_code FROM process_leases "
            "WHERE kind = 'codex_app_server'"
        ).fetchone()
        assert lease_row is not None
        assert lease_row["state"] == "stopped"
        assert lease_row["stop_reason"] == "exited"
        assert lease_row["exit_code"] == 0
        assert client._lease_id is None

        # A repeat abort() is a no-op: no exception, lease left as-is.
        await client.abort()
        still_row = database.execute(
            "SELECT state, exit_code FROM process_leases "
            "WHERE kind = 'codex_app_server'"
        ).fetchone()
        assert (still_row["state"], still_row["exit_code"]) == ("stopped", 0)
    finally:
        database.close()


@pytest.mark.asyncio
async def test_abort_never_settles_custody_while_the_group_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hermes_orchestrator.codex_rpc as codex_rpc

    database = Database.open(tmp_path / "state.db")
    try:
        processes = ProcessRegistry(database, EventStore(database), grace_seconds=1.0)
        script = _rpc_write_script(
            tmp_path, "fork_after_handshake_b.py", _FORK_AFTER_HANDSHAKE_SCRIPT
        )
        captured: list[asyncio.subprocess.Process] = []
        client = CodexRpcClient(
            [sys.executable, str(script)],
            processes=processes,
            project_key="demo",
            process_factory=_rpc_capturing_process_factory(captured),
        )
        await client.start()
        assert len(captured) == 1
        process = captured[0]
        pid = process.pid
        real_killpg = codex_rpc.os.killpg

        def fake_killpg(target_pgid: int, sig: int) -> None:
            # Simulate an unkillable survivor for OUR group only: the
            # SIGKILL is swallowed and the existence probe (sig 0)
            # keeps reporting the group present, for every poll.
            if target_pgid != pid:
                real_killpg(target_pgid, sig)
                return
            return None

        monkeypatch.setattr(codex_rpc, "_GROUP_REAP_SECONDS", 0.05)
        monkeypatch.setattr(codex_rpc.os, "killpg", fake_killpg)

        started_at = time.monotonic()
        await client.abort()
        elapsed = time.monotonic() - started_at
        assert elapsed < 1.0, elapsed

        # ``_kill_group`` reported False (never verified gone): custody
        # is NOT settled -- the lease stays active and the client keeps
        # its lease id, because a survivor was never disproven.
        lease_row = database.execute(
            "SELECT state, exit_code FROM process_leases "
            "WHERE kind = 'codex_app_server'"
        ).fetchone()
        assert lease_row is not None
        assert lease_row["state"] == "active"
        assert lease_row["exit_code"] is None
        assert client._lease_id is not None

        # Restore the real ``killpg`` (and the short reap window) and
        # repeat cleanup: idempotent, and now it actually succeeds.
        monkeypatch.undo()

        second_started_at = time.monotonic()
        await client.abort()
        second_elapsed = time.monotonic() - second_started_at
        assert second_elapsed < 1.0, second_elapsed

        await _rpc_assert_group_gone(pid)

        settled_row = database.execute(
            "SELECT state, stop_reason, exit_code FROM process_leases "
            "WHERE kind = 'codex_app_server'"
        ).fetchone()
        assert settled_row is not None
        assert settled_row["state"] == "stopped"
        assert settled_row["stop_reason"] == "exited"
        assert client._lease_id is None
    finally:
        database.close()


@pytest.mark.asyncio
async def test_close_kills_a_descendant_forked_when_the_leader_saw_eof(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        processes = ProcessRegistry(database, EventStore(database), grace_seconds=1.0)
        script = _rpc_write_script(tmp_path, "fork_on_eof_c.py", _FORK_ON_EOF_SCRIPT)
        captured: list[asyncio.subprocess.Process] = []
        client = CodexRpcClient(
            [sys.executable, str(script)],
            processes=processes,
            project_key="demo",
            process_factory=_rpc_capturing_process_factory(captured),
        )
        await client.start()
        assert len(captured) == 1
        process = captured[0]
        pid = process.pid

        started_at = time.monotonic()
        await client.close()
        elapsed = time.monotonic() - started_at

        assert elapsed < 1.0, elapsed
        # The leader stayed alive (answering requests) until ``close``
        # closed stdin; only then did it fork and exit 0.
        assert process.returncode == 0

        await _rpc_assert_group_gone(pid)

        lease_row = database.execute(
            "SELECT state, stop_reason, exit_code FROM process_leases "
            "WHERE kind = 'codex_app_server'"
        ).fetchone()
        assert lease_row is not None
        assert lease_row["state"] == "stopped"
        assert lease_row["stop_reason"] == "exited"
        assert lease_row["exit_code"] == 0
        assert client._lease_id is None
    finally:
        database.close()


# -- INFRA-301 (Sol 033eafc2): once an owned group is conclusively gone,
# its numeric id is RETIRED -- a later close/abort/terminate must never
# signal it again (the kernel may have reused it for a foreign group),
# while a group whose disappearance was never established stays
# retryable. Signals are mocked here so a "reused" id can be simulated
# without any real process being targeted.
# -------------------------------------------------------------------------


class _SignalLedger:
    """Wraps ``os.killpg``: real behaviour until ``retire(pgid)`` is
    called, after which any signal to that pgid is recorded as a
    violation and answered as if a foreign group now owned it."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.retired: set[int] = set()
        self.calls: list[tuple[int, int]] = []
        self.violations: list[tuple[int, int]] = []

    def __call__(self, pgid: int, sig: int) -> None:
        self.calls.append((pgid, sig))
        if pgid in self.retired:
            self.violations.append((pgid, sig))
            return None  # a reused id: the signal "succeeds"
        return self._real(pgid, sig)


async def _client_with_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> tuple[CodexRpcClient, asyncio.subprocess.Process, _SignalLedger, Database]:
    import hermes_orchestrator.codex_rpc as codex_rpc

    database = Database.open(tmp_path / f"{name}.db")
    processes = ProcessRegistry(database, EventStore(database), grace_seconds=1.0)
    script = _rpc_write_script(tmp_path, f"{name}.py", _FORK_ON_EOF_SCRIPT)
    captured: list[asyncio.subprocess.Process] = []
    client = CodexRpcClient(
        [sys.executable, str(script)],
        processes=processes,
        project_key="demo",
        process_factory=_rpc_capturing_process_factory(captured),
    )
    ledger = _SignalLedger(codex_rpc.os.killpg)
    monkeypatch.setattr(codex_rpc.os, "killpg", ledger)
    await client.start()
    return client, captured[0], ledger, database


def _lease_state(database: Database) -> tuple[Any, Any]:
    row = database.execute(
        "SELECT state, exit_code FROM process_leases WHERE kind = 'codex_app_server'"
    ).fetchone()
    return (row["state"], row["exit_code"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first,second",
    [("abort", "abort"), ("close", "abort"), ("close", "close")],
    ids=["abort-abort", "close-abort", "close-close"],
)
async def test_repeat_cleanup_never_signals_a_retired_group_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    client, process, ledger, database = await _client_with_ledger(
        tmp_path, monkeypatch, f"retire_{first}_{second}"
    )
    try:
        pid = process.pid
        await getattr(client, first)()
        # The first cleanup verified the group gone (the descendant the
        # leader forked on EOF included) and released custody.
        await _rpc_assert_group_gone(pid)
        assert _lease_state(database)[0] == "stopped"
        assert client._lease_id is None
        assert pid in client._retired_pgids
        assert any(target == pid for target, _ in ledger.calls)

        # The kernel hands the same numeric id to a FOREIGN group.
        ledger.retired.add(pid)
        before = len(ledger.calls)

        await getattr(client, second)()

        assert ledger.violations == []
        assert [c for c in ledger.calls[before:] if c[0] == pid] == []
        assert _lease_state(database)[0] == "stopped"
        assert client._lease_id is None
    finally:
        database.close()


@pytest.mark.asyncio
async def test_unresolved_group_is_not_retired_and_stays_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hermes_orchestrator.codex_rpc as codex_rpc

    client, process, ledger, database = await _client_with_ledger(
        tmp_path, monkeypatch, "unresolved"
    )
    try:
        pid = process.pid
        real = ledger._real

        def swallow(pgid: int, sig: int) -> None:
            # Our group survives every signal (never disproven gone).
            if pgid == pid:
                return None
            return real(pgid, sig)

        monkeypatch.setattr(codex_rpc.os, "killpg", swallow)
        monkeypatch.setattr(codex_rpc, "_GROUP_REAP_SECONDS", 0.05)
        await client.abort()
        assert pid not in client._retired_pgids
        assert client._process is process
        assert client._lease_id is not None
        assert _lease_state(database)[0] == "active"

        # Custody retained -> the repeat cleanup signals the group again
        # and, once it is really gone, retires it.
        monkeypatch.setattr(codex_rpc.os, "killpg", ledger)
        monkeypatch.setattr(codex_rpc, "_GROUP_REAP_SECONDS", 0.3)
        await client.abort()
        await _rpc_assert_group_gone(pid)
        assert pid in client._retired_pgids
        assert client._process is None
        assert _lease_state(database)[0] == "stopped"
    finally:
        database.close()


@pytest.mark.asyncio
async def test_restart_reclaims_a_retired_group_id_for_the_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hermes_orchestrator.codex_rpc as codex_rpc

    database = Database.open(tmp_path / "restart.db")
    try:
        processes = ProcessRegistry(database, EventStore(database), grace_seconds=1.0)
        script = _rpc_write_script(tmp_path, "restart.py", _FORK_ON_EOF_SCRIPT)
        captured: list[asyncio.subprocess.Process] = []
        client_box: list[CodexRpcClient] = []

        async def factory(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await asyncio.create_subprocess_exec(*args, **kwargs)
            captured.append(process)
            # Simulate the kernel reusing a RETIRED id for the new
            # session: the id is retired before ``start`` records the
            # spawn, and ``start`` must reclaim it as ours.
            client_box[0]._retired_pgids.add(process.pid)
            return process

        client = CodexRpcClient(
            [sys.executable, str(script)],
            processes=processes,
            project_key="demo",
            process_factory=factory,
        )
        client_box.append(client)
        ledger = _SignalLedger(codex_rpc.os.killpg)
        monkeypatch.setattr(codex_rpc.os, "killpg", ledger)

        await client.start()
        pid = captured[0].pid
        assert pid not in client._retired_pgids

        await client.abort()

        assert any(target == pid for target, _ in ledger.calls)
        await _rpc_assert_group_gone(pid)
        assert pid in client._retired_pgids
        assert database.execute(
            "SELECT count(*) FROM process_leases WHERE kind = 'codex_app_server' "
            "AND state = 'stopped'"
        ).fetchone()[0] == 1
    finally:
        database.close()
