"""TelegramChannel, delivery guarantees (Task 5 review leftovers).

Failure modes pinned here:
1. a restart loses a question that was queued but never sent (the phone must
   get every question), or re-sends one that was delivered;
2. a question with no messages row at all is never posted;
3. record_message failing drops the notification instead of sending it;
4. a failure stamping the external id is logged as "message dropped";
5. a 5xx is retried without backoff; a 403 (blocked bot) blocks the queue.
"""

import asyncio
import contextlib
import logging

import pytest

from switchboard.channels.telegram_api import TelegramError
from tests.telegram_fakes import ask_decision, make_env


@pytest.fixture
def env(tmp_path, config):
    return make_env(tmp_path, config)


async def test_restart_requeues_unsent_questions_only(env) -> None:
    _r2, q2, p2 = await ask_decision(env, question="Size?")
    await env.channel.flush()  # q2 was delivered before the crash
    _r1, q1, p1 = await ask_decision(env)  # queued, never sent: the crash loses it
    env.api.sent.clear()
    assert env.core.question_message(q1.id, "telegram").external_id is None
    restarted = env.new_channel()
    restarted.resend_undelivered()
    await restarted.flush()
    [msg] = env.api.sent
    assert "Colour?" in msg["text"] and msg["buttons"] is not None
    row = env.core.question_message(q1.id, "telegram")
    assert row.external_id == str(msg["message_id"])
    assert env.core.question_message(q2.id, "telegram").external_id is not None
    restarted.resend_undelivered()  # everything delivered now: nothing to do
    await restarted.flush()
    assert len(env.api.sent) == 1
    p1.cancel()
    p2.cancel()


async def test_restart_posts_a_question_that_has_no_message_row(env) -> None:
    env.manager.listeners.clear()  # the question was raised with no channel
    _run, q, pending = await ask_decision(env)
    assert env.core.question_message(q.id, "telegram") is None
    env.channel.resend_undelivered()
    await env.channel.flush()
    [msg] = env.api.sent
    assert "Colour?" in msg["text"]
    assert env.core.question_message(q.id, "telegram").external_id is not None
    pending.cancel()


async def test_resend_does_not_duplicate_what_is_already_queued(env) -> None:
    _run, _q, pending = await ask_decision(env)  # listener queued it already
    env.channel.resend_undelivered()
    await env.channel.flush()
    assert len(env.api.sent) == 1
    pending.cancel()


async def test_answered_questions_are_not_resent(env) -> None:
    _run, q, pending = await ask_decision(env)
    await env.manager.answer(q.id, {"answers": {"Colour?": "red"}}, via="web")
    await asyncio.wait_for(pending, 1)
    restarted = env.new_channel()
    restarted.resend_undelivered()
    await restarted.flush()
    assert env.api.sent == []


async def test_record_message_failure_still_sends(env, monkeypatch, caplog) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(env.core, "record_message", boom)
    _run, _q, pending = await ask_decision(env)
    await env.channel.flush()
    [msg] = env.api.sent
    assert "Colour?" in msg["text"] and msg["buttons"] is not None
    assert "disk full" in caplog.text
    pending.cancel()


async def test_stamp_failure_is_logged_accurately(env, monkeypatch, caplog) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("db locked")

    monkeypatch.setattr(env.core, "set_message_external_id", boom)
    env.channel.post("hello", message_id="m_x")
    with caplog.at_level(logging.WARNING):
        task = asyncio.create_task(env.channel.send_loop())
        for _ in range(100):
            if env.api.sent:
                break
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert [m["text"] for m in env.api.sent] == ["hello"]
    assert "sent but could not record" in caplog.text
    assert "dropped" not in caplog.text


async def test_server_errors_back_off_then_send(env) -> None:
    env.api.failures = [
        TelegramError("sendMessage", 502, "Bad Gateway"),
        TelegramError("sendMessage", 500, "oops"),
    ]
    env.channel.post("hello")
    await env.channel.flush()
    assert env.sleeps == [1.0, 2.0]
    assert [m["text"] for m in env.api.sent] == ["hello"]


async def test_forbidden_is_dropped_and_the_queue_moves_on(env, caplog) -> None:
    env.api.failures = [TelegramError("sendMessage", 403, "bot was blocked")]
    env.channel.post("a")
    env.channel.post("b")
    await env.channel.flush()
    assert [m["text"] for m in env.api.sent] == ["b"]
    assert "bot was blocked" in caplog.text
