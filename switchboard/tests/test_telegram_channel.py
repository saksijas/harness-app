"""TelegramChannel, outgoing side.

Failure modes pinned here:
1. a question never reaches Telegram or its message id is not stored;
2. 429 retried before retry_after;
3. a network outage drops messages or retries without backoff;
4. more than one message per second;
5. a permanently rejected message blocks the queue;
6. a rendering or listener error breaks the agent's question;
7. an unexpected error kills the send loop;
8. a missing or malformed retry_after crashes or busy-loops the sender.
"""

import asyncio
import contextlib

import httpx
import pytest

import switchboard.channels.telegram as telegram_module
from switchboard.channels.render import utf16_len
from switchboard.channels.telegram_api import TelegramError
from tests.telegram_fakes import BASE, ask_decision, make_env


@pytest.fixture
def env(tmp_path, config):
    return make_env(tmp_path, config)


async def test_question_is_sent_with_buttons_and_stamped(env) -> None:
    run, q, pending = await ask_decision(env)
    await env.channel.flush()
    [msg] = env.api.sent
    assert msg["chat_id"] == 42
    # repolish Task 7 (C30): the head names the role, never the run id
    assert "Fix readme" in msg["text"] and run.id not in msg["text"]
    assert "Colour?" in msg["text"] and f"{BASE}/q/{q.id}" in msg["text"]
    assert [[b["text"] for b in row] for row in msg["buttons"]] == [["red"], ["blue"]]
    row = env.core.question_message(q.id, "telegram")
    assert row.direction == "core_to_user"
    assert row.external_id == str(msg["message_id"])
    pending.cancel()


@pytest.mark.parametrize("bad", [None, "soon", -4, 0, True, 3.5e9])
async def test_malformed_retry_after_falls_back(env, bad) -> None:
    env.api.failures = [TelegramError("sendMessage", 429, "Too Many", retry_after=bad)]
    env.channel.post("hello")
    await env.channel.flush()
    assert env.sleeps == [5.0]
    assert [m["text"] for m in env.api.sent] == ["hello"]


async def test_rate_limited_send_waits_retry_after(env) -> None:
    env.api.failures = [TelegramError("sendMessage", 429, "Too Many", retry_after=3)]
    env.channel.post("hello")
    await env.channel.flush()
    assert env.sleeps == [3.0]
    assert [m["text"] for m in env.api.sent] == ["hello"]


async def test_network_errors_back_off_then_send(env) -> None:
    env.api.failures = [httpx.ConnectError("down"), httpx.ConnectError("down")]
    env.channel.post("hello")
    await env.channel.flush()
    assert env.sleeps == [1.0, 2.0] and len(env.api.sent) == 1


async def test_at_most_one_message_per_second(env) -> None:
    env.channel.post("a")
    env.channel.post("b")
    await env.channel.flush()
    assert env.sleeps == [1.0]
    assert [m["text"] for m in env.api.sent] == ["a", "b"]


async def test_bad_request_is_dropped_and_the_queue_moves_on(env, caplog) -> None:
    env.api.failures = [TelegramError("sendMessage", 400, "message is too long")]
    env.channel.post("a")
    env.channel.post("b")
    await env.channel.flush()
    assert [m["text"] for m in env.api.sent] == ["b"]
    assert "message is too long" in caplog.text


async def test_unrenderable_question_still_reaches_the_user(env, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise KeyError("label")

    monkeypatch.setattr(telegram_module, "render_question", boom)
    run, q, pending = await ask_decision(env)
    assert env.core.pending_question_for(run.id).id == q.id
    await env.channel.flush()
    [msg] = env.api.sent
    assert msg["text"] == f"New decision question: {BASE}/q/{q.id}"
    assert msg["buttons"] is None
    pending.cancel()


async def test_listener_ignores_other_events_and_never_raises(env) -> None:
    await env.channel.listener("run_idle", {"run_id": "r_x"})
    await env.channel.listener("question", {"question_id": "q_missing"})
    await env.channel.listener("question", {})
    await env.channel.flush()
    assert env.api.sent == []


async def test_send_to_user_records_and_truncates(env) -> None:
    await env.channel.send_to_user("x" * 5000)
    await env.channel.flush()
    [row] = env.core.recent_messages()
    assert row.direction == "orch_to_user" and row.text == "x" * 5000
    assert row.external_id == "100"
    sent = env.api.sent[0]["text"]
    assert utf16_len(sent) <= 3500 and sent.endswith(f"{BASE}/")


async def test_send_loop_survives_unexpected_errors(env, caplog) -> None:
    env.api.failures = [RuntimeError("boom")]
    loop_task = asyncio.create_task(env.channel.send_loop())
    env.channel.post("a")
    env.channel.post("b")
    for _ in range(100):
        if env.api.sent:
            break
        await asyncio.sleep(0)
    loop_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await loop_task
    assert [m["text"] for m in env.api.sent] == ["b"]
    assert "boom" in caplog.text


async def test_text_helpers_live_in_a_neutral_module() -> None:
    from switchboard import text
    from switchboard.channels import render
    from switchboard.core import snapshot

    assert render.truncate is text.truncate and render.utf16_len is text.utf16_len
    assert render.MAX_UNITS == text.MAX_UNITS == 3500
    assert snapshot.truncate is text.truncate
