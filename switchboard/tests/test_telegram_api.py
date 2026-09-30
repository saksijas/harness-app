"""TelegramApi against httpx.MockTransport.

Failure modes pinned here:
1. the read timeout is shorter than the long poll;
2. parse_mode breaks on agent text;
3. retry_after is lost on 429;
4. a non-JSON error page crashes the caller;
5. the bot token leaks into logs or exception text.
"""

import json
import logging

import httpx
import pytest

from switchboard.channels.telegram_api import POLL_TIMEOUT, TelegramApi, TelegramError

TOKEN = "123456:SECRET-token"


def api_with(handler) -> TelegramApi:
    return TelegramApi(TOKEN, transport=httpx.MockTransport(handler))


def ok(result) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


async def test_send_message_payload_is_plain_text() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return ok({"message_id": 7})

    api = api_with(handler)
    text = "<b>not html</b> *not markdown* _x_ 😀"
    buttons = [[{"text": "Allow", "callback_data": "a:q_1:y"}]]
    assert await api.send_message(42, text, buttons=buttons, reply_to=5) == {
        "message_id": 7
    }
    request = seen[0]
    assert request.url.path == f"/bot{TOKEN}/sendMessage"
    body = json.loads(request.content)
    assert body["chat_id"] == 42 and body["text"] == text
    assert "parse_mode" not in body
    assert body["reply_markup"] == {"inline_keyboard": buttons}
    assert body["reply_parameters"] == {
        "message_id": 5,
        "allow_sending_without_reply": True,
    }
    await api.send_message(42, "no extras")
    body = json.loads(seen[1].content)
    assert "reply_markup" not in body and "reply_parameters" not in body
    await api.close()


async def test_get_updates_long_poll() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return ok([{"update_id": 1}])

    api = api_with(handler)
    assert await api.get_updates(offset=10) == [{"update_id": 1}]
    assert json.loads(seen[0].content) == {
        "offset": 10,
        "timeout": POLL_TIMEOUT,
        "allowed_updates": ["message", "callback_query"],
    }
    assert seen[0].extensions["timeout"]["read"] > POLL_TIMEOUT
    await api.get_updates(offset=None)
    assert "offset" not in json.loads(seen[1].content)
    await api.close()


async def test_rate_limit_carries_retry_after() -> None:
    api = api_with(
        lambda r: httpx.Response(
            429,
            json={
                "ok": False,
                "error_code": 429,
                "description": "Too Many Requests: retry after 3",
                "parameters": {"retry_after": 3},
            },
        )
    )
    with pytest.raises(TelegramError) as info:
        await api.send_message(42, "x")
    assert info.value.status == 429 and info.value.retry_after == 3
    assert info.value.retryable
    await api.close()


async def test_bad_request_is_final_and_hides_the_token() -> None:
    api = api_with(
        lambda r: httpx.Response(
            400,
            json={"ok": False, "error_code": 400, "description": "chat not found"},
        )
    )
    with pytest.raises(TelegramError) as info:
        await api.edit_message_text(42, 1, "x")
    assert not info.value.retryable and "chat not found" in str(info.value)
    assert TOKEN not in str(info.value)
    await api.close()


async def test_non_json_gateway_error_is_retryable() -> None:
    api = api_with(lambda r: httpx.Response(502, text="<html>Bad Gateway</html>"))
    with pytest.raises(TelegramError) as info:
        await api.answer_callback_query("cb1", "done")
    assert info.value.status == 502 and info.value.retryable
    await api.close()


async def test_token_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    api = api_with(lambda r: ok({"message_id": 1}))
    await api.send_message(42, "hello")
    await api.answer_callback_query("cb1", "done")
    await api.close()
    assert TOKEN not in caplog.text
