"""TelegramChannel, delivery guarantees (Task 5 review leftovers).

Failure modes pinned here:
1. a restart loses a question that was queued but never sent (the phone must
   get every question), or re-sends one that was delivered;
2. (Pair Task 3, R8) a pending question no gate ever saw (restored state) is
   pushed at a restart instead of being recorded seeded and left to the web;
3. (Pair Task 3) recording the question's row and item failing breaks the
   agent's question (the listener must never raise) or is not logged;
4. a failure stamping the external id is logged as "message dropped";
5. a 5xx is retried without backoff; a 403 (blocked bot) blocks the queue.
6. a restart loses an orchestrator reply that was queued but never sent (the
   outbox is in memory), re-sends one that was delivered or is still queued,
   sends a reply recorded for the web (no Telegram), or keeps re-sending an
   old undeliverable reply on every restart (ruling final minors).
7. a question whose buttons Telegram rejects (400: too many buttons, a label
   or callback too long) never arrives; or the retry without buttons loops.
"""

import asyncio
import contextlib
import logging

import pytest

from switchboard import attention_store  # Pair Task 3
from switchboard.channels.telegram_api import TelegramError
from tests.telegram_fakes import BASE, ask_decision, make_env, post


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


async def test_restart_seeds_a_question_no_gate_saw(env) -> None:
    env.manager.listeners.clear()  # the question was raised with no channel
    _run, q, pending = await ask_decision(env)
    assert env.core.question_message(q.id, "telegram") is None
    env.channel.resend_undelivered()
    await env.channel.flush()
    assert env.api.sent == []  # Pair Task 3: restored state is never news
    item = attention_store.item_for_key(env.core, f"question:{q.id}")
    assert item is not None and item.seeded and item.decision == "interrupt"
    env.channel.resend_undelivered()  # seeded once, never sent
    await env.channel.flush()
    assert env.api.sent == []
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


async def test_record_failure_is_logged_and_the_question_stays(
    env, monkeypatch, caplog
) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(env.core, "_record_message_tx", boom)
    run, q, pending = await ask_decision(env)
    await env.channel.flush()
    assert env.api.sent == []  # no item, no send (Pair Task 3)
    assert "disk full" in caplog.text
    assert env.core.pending_question_for(run.id).id == q.id
    pending.cancel()


async def test_stamp_failure_is_logged_accurately(env, monkeypatch, caplog) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("db locked")

    monkeypatch.setattr(env.core, "set_message_external_id", boom)
    post(env, "hello", message_id="m_x")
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
    post(env, "hello")
    await env.channel.flush()
    assert env.sleeps == [1.0, 2.0]
    assert [m["text"] for m in env.api.sent] == ["hello"]


async def test_forbidden_is_dropped_and_the_queue_moves_on(env, caplog) -> None:
    env.api.failures = [TelegramError("sendMessage", 403, "bot was blocked")]
    post(env, "a")
    post(env, "b")
    await env.channel.flush()
    assert [m["text"] for m in env.api.sent] == ["b"]
    assert "bot was blocked" in caplog.text


async def test_restart_resends_an_unsent_orchestrator_reply_once(env) -> None:
    await env.channel.send_to_user("delivered", wake="user_message")
    await env.channel.flush()
    # queued; the crash loses it
    await env.channel.send_to_user("y" * 5000, wake="user_message")
    env.api.sent.clear()
    restarted = env.new_channel()
    restarted.resend_undelivered()
    restarted.resend_undelivered()  # already queued: not twice
    await restarted.flush()
    [msg] = env.api.sent
    assert msg["text"].startswith("y") and msg["text"].endswith(f"{BASE}/")
    assert msg["buttons"] is None
    rows = [m for m in env.core.recent_messages() if m.direction == "orch_to_user"]
    assert all(m.external_id is not None for m in rows)
    restarted.resend_undelivered()  # everything delivered now
    await restarted.flush()
    assert len(env.api.sent) == 1


async def test_resend_skips_web_replies_and_replies_queued_now(env) -> None:
    env.core.record_message("orch_to_user", "web", "no telegram back then")
    await env.channel.send_to_user("queued right now", wake="user_message")
    env.channel.resend_undelivered()
    await env.channel.flush()
    assert [m["text"] for m in env.api.sent] == ["queued right now"]


async def test_old_undeliverable_reply_is_not_resent_forever(env) -> None:
    env.api.failures = [TelegramError("sendMessage", 403, "bot was blocked")]
    await env.channel.send_to_user("rejected", wake="user_message")
    await env.channel.send_to_user("later, delivered", wake="user_message")
    await env.channel.flush()
    env.api.sent.clear()
    restarted = env.new_channel()
    restarted.resend_undelivered()
    await restarted.flush()
    assert env.api.sent == []


async def test_rejected_buttons_fall_back_to_the_link(env, caplog) -> None:
    _run, q, pending = await ask_decision(env)
    env.api.failures = [
        TelegramError("sendMessage", 400, "Bad Request: BUTTON_DATA_INVALID")
    ]
    await env.channel.flush()
    [msg] = env.api.sent
    assert msg["buttons"] is None and f"{BASE}/q/{q.id}" in msg["text"]
    row = env.core.question_message(q.id, "telegram")
    assert row.external_id == str(msg["message_id"])  # replies still answer it
    assert "BUTTON_DATA_INVALID" in caplog.text
    pending.cancel()


async def test_buttonless_retry_happens_once(env) -> None:
    _run, q, pending = await ask_decision(env)
    env.api.failures = [
        TelegramError("sendMessage", 400, "Bad Request: one"),
        TelegramError("sendMessage", 400, "Bad Request: two"),
    ]
    post(env, "next")
    await env.channel.flush()
    assert [m["text"] for m in env.api.sent] == ["next"]
    assert env.core.question_message(q.id, "telegram").external_id is None
    pending.cancel()
