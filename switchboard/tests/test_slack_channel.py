"""SlackChannel: Web API calls, the Socket Mode loop and catch-up."""

import asyncio
import json

import pytest

from switchboard.channels.slack import (
    SlackChannel,
    SlackError,
    SlackEvent,
    SocketClosed,
)

BOT = "U0BOT"


class FakeTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.replies: dict[str, list[dict]] = {}

    async def call(self, method, token, payload):
        self.calls.append((method, token, dict(payload)))
        queue = self.replies.get(method)
        if queue:
            return queue.pop(0)
        if method == "apps.connections.open":
            return {"ok": True, "url": "wss://fake"}
        if method == "auth.test":
            return {"ok": True, "user_id": BOT}
        if method == "chat.postMessage":
            return {"ok": True, "ts": "1.5"}
        return {"ok": True}


class FakeSocket:
    """Yields scripted frames, then SocketClosed(final=True)."""

    def __init__(self, frames, log) -> None:
        self.frames = list(frames)
        self.log = log
        self.closed = False

    async def recv(self):
        if not self.frames:
            raise SocketClosed(final=True)
        return self.frames.pop(0)

    async def send(self, message):
        self.log.append(("ack", json.loads(message)["envelope_id"]))

    async def close(self):
        self.closed = True


def envelope(eid, event, kind="events_api"):
    return json.dumps({"envelope_id": eid, "type": kind, "payload": {"event": event}})


MENTION = {
    "type": "app_mention",
    "channel": "C1",
    "ts": "10.1",
    "user": "U1",
    "text": f"<@{BOT}> hi",
}


def make(log, transport, connect, handler=None, sleeps=None):
    async def on_mention(event: SlackEvent) -> None:
        log.append(("handled", event.ts))
        if handler:
            await handler(event)

    async def sleep(seconds):
        if sleeps is not None:
            sleeps.append(seconds)
        await asyncio.sleep(0)

    return SlackChannel(
        "xapp-SECRET",
        "xoxb-SECRET",
        on_mention,
        transport=transport,
        connect=connect,
        sleep=sleep,
    )


async def run_until_done(channel):
    await channel.start()
    await asyncio.wait_for(channel._task, 2)


async def test_envelope_acked_before_handler() -> None:
    log: list = []
    sock = FakeSocket([envelope("e1", MENTION)], log)

    async def connect(url):
        return sock

    channel = make(log, FakeTransport(), connect)
    await run_until_done(channel)
    assert log == [("ack", "e1"), ("handled", "10.1")]
    assert sock.closed


async def test_handler_failure_still_acked_and_loop_continues() -> None:
    log: list = []
    other = {**MENTION, "ts": "11.1"}
    sock = FakeSocket([envelope("e1", MENTION), envelope("e2", other)], log)

    async def connect(url):
        return sock

    async def boom(event):
        raise RuntimeError("handler broke")

    channel = make(log, FakeTransport(), connect, handler=boom)
    await run_until_done(channel)
    assert log == [
        ("ack", "e1"),
        ("handled", "10.1"),
        ("ack", "e2"),
        ("handled", "11.1"),
    ]


async def test_non_mention_and_bot_events_are_acked_not_handled() -> None:
    log: list = []
    frames = [
        envelope("a", {**MENTION, "bot_id": "B1"}),
        envelope("b", {**MENTION, "type": "message"}),
        envelope("c", {**MENTION, "subtype": "edited"}),
        envelope("d", {}, kind="hello"),
        "not json",
    ]
    sock = FakeSocket(frames, log)

    async def connect(url):
        return sock

    channel = make(log, FakeTransport(), connect)
    await run_until_done(channel)
    assert log == [("ack", "a"), ("ack", "b"), ("ack", "c"), ("ack", "d")]


async def test_reconnect_with_backoff() -> None:
    log: list = []
    sleeps: list = []
    attempts = {"n": 0}
    sockets: list[FakeSocket] = []

    async def connect(url):
        attempts["n"] += 1
        if attempts["n"] <= 3:
            raise OSError("down")
        sock = FakeSocket([envelope("e1", MENTION)], log)
        sockets.append(sock)
        return sock

    channel = make(log, FakeTransport(), connect, sleeps=sleeps)
    await run_until_done(channel)
    assert sleeps == [1.0, 2.0, 4.0]
    assert ("handled", "10.1") in log


async def test_backoff_caps_and_resets_after_connect() -> None:
    log: list = []
    sleeps: list = []
    plan = ["fail"] * 8 + ["ok", "fail", "final"]

    async def connect(url):
        step = plan.pop(0)
        if step == "fail":
            raise OSError("down")
        if step == "ok":
            return FakeSocket([envelope("x", {"type": "x"}, kind="disconnect")], log)
        return FakeSocket([], log)

    channel = make(log, FakeTransport(), connect, sleeps=sleeps)
    await run_until_done(channel)
    assert sleeps[:8] == [1, 2, 4, 8, 16, 32, 60, 60]
    assert sleeps[8:] == [1]


async def test_disconnect_request_reconnects() -> None:
    log: list = []
    sockets = [
        FakeSocket([envelope("d", {}, kind="disconnect")], log),
        FakeSocket([envelope("e1", MENTION)], log),
    ]

    async def connect(url):
        return sockets.pop(0)

    channel = make(log, FakeTransport(), connect)
    await run_until_done(channel)
    assert log == [("ack", "d"), ("ack", "e1"), ("handled", "10.1")]


async def test_stop_cancels_the_loop() -> None:
    log: list = []

    class Hang(FakeSocket):
        async def recv(self):
            await asyncio.sleep(3600)

    async def connect(url):
        return Hang([], log)

    channel = make(log, FakeTransport(), connect)
    await channel.start()
    await asyncio.sleep(0.01)
    await channel.stop()
    assert channel._task is None


async def test_reply_react_unreact_use_bot_token() -> None:
    t = FakeTransport()
    channel = make([], t, None)
    assert await channel.reply("C1", "9.9", "hello") == "1.5"
    await channel.react("C1", "9.9", "eyes")
    await channel.unreact("C1", "9.9", "eyes")
    assert [(m, tok) for m, tok, _ in t.calls] == [
        ("chat.postMessage", "xoxb-SECRET"),
        ("reactions.add", "xoxb-SECRET"),
        ("reactions.remove", "xoxb-SECRET"),
    ]
    assert t.calls[0][2] == {
        "channel": "C1",
        "text": "hello",
        "unfurl_links": False,
        "thread_ts": "9.9",
    }


async def test_idempotent_reaction_errors_are_swallowed_others_raise() -> None:
    t = FakeTransport()
    t.replies["reactions.add"] = [{"ok": False, "error": "already_reacted"}]
    channel = make([], t, None)
    await channel.react("C1", "1", "eyes")
    t.replies["reactions.add"] = [{"ok": False, "error": "ratelimited"}]
    with pytest.raises(SlackError) as info:
        await channel.react("C1", "1", "eyes")
    assert info.value.retryable
    assert "xoxb" not in str(info.value)


async def test_catch_up_returns_unhandled_mentions_oldest_first() -> None:
    t = FakeTransport()
    t.replies["conversations.history"] = [
        {
            "ok": True,
            "messages": [
                {"ts": "30.0", "user": "U1", "text": f"<@{BOT}> b"},
                {"ts": "20.0", "user": "U1", "text": "no mention"},
                {"ts": "10.0", "user": "U1", "text": f"<@{BOT}> a", "thread_ts": "5.0"},
                {"ts": "25.0", "bot_id": "B", "text": f"<@{BOT}> bot"},
            ],
        }
    ]
    channel = make([], t, None)
    events = await channel.catch_up(["C1"], 24, now=100000.0)
    assert [(e.channel, e.ts, e.thread_ts) for e in events] == [
        ("C1", "10.0", "5.0"),
        ("C1", "30.0", None),
    ]
    history = next(p for m, _, p in t.calls if m == "conversations.history")
    assert float(history["oldest"]) == 100000.0 - 24 * 3600
    assert await channel.catch_up(["C1"], 0) == []


async def test_catch_up_survives_a_failing_channel() -> None:
    t = FakeTransport()
    t.replies["conversations.history"] = [{"ok": False, "error": "channel_not_found"}]
    channel = make([], t, None)
    assert await channel.catch_up(["C1"], 24) == []


def test_repr_hides_tokens() -> None:
    channel = make([], FakeTransport(), None)
    assert "SECRET" not in repr(channel) and "SECRET" not in repr(channel._app)


async def test_ack_send_failure_reconnects_and_continues() -> None:
    from websockets.exceptions import ConnectionClosed

    log: list = []
    sleeps: list = []

    class BadAck(FakeSocket):
        async def send(self, message):
            raise ConnectionClosed(None, None)

    sockets = [
        BadAck([envelope("e1", MENTION)], log),
        FakeSocket([envelope("e2", {**MENTION, "ts": "12.1"})], log),
    ]

    async def connect(url):
        return sockets.pop(0)

    channel = make(log, FakeTransport(), connect, sleeps=sleeps)
    await run_until_done(channel)
    assert log == [("ack", "e2"), ("handled", "12.1")]
    assert sleeps == [1.0]


async def test_recv_error_and_cycle_bug_back_off_and_continue() -> None:
    log: list = []
    sleeps: list = []

    class BadRecv(FakeSocket):
        async def recv(self):
            raise RuntimeError("boom xoxb-SECRET")

    sockets = [BadRecv([], log), FakeSocket([envelope("e1", MENTION)], log)]

    async def connect(url):
        return sockets.pop(0)

    channel = make(log, FakeTransport(), connect, sleeps=sleeps)
    await run_until_done(channel)
    assert sleeps == [1.0]
    assert log == [("ack", "e1"), ("handled", "10.1")]


async def test_stop_ends_loop_promptly_after_a_failed_cycle() -> None:
    log: list = []
    n = {"c": 0}

    class Hang(FakeSocket):
        async def recv(self):
            await asyncio.sleep(3600)

    async def connect(url):
        n["c"] += 1
        if n["c"] == 1:
            raise RuntimeError("once")
        return Hang([], log)

    channel = make(log, FakeTransport(), connect)
    await channel.start()
    await asyncio.sleep(0.01)
    assert n["c"] == 2
    await asyncio.wait_for(channel.stop(), 1)
    assert channel._task is None


# -- 077 F2: the connection state the PR reviews page and doctor show ---------------


async def test_connected_while_the_socket_is_open_and_last_event_time() -> None:
    log: list = []
    seen: list[tuple[bool, float | None]] = []
    channel = None

    async def handler(event):
        assert channel is not None
        seen.append((channel.connected, channel.last_event_at))

    sock = FakeSocket([envelope("e1", MENTION)], log)

    async def connect(url):
        return sock

    channel = make(log, FakeTransport(), connect, handler=handler)
    assert channel.connected is False and channel.last_event_at is None
    await run_until_done(channel)
    [(connected, last)] = seen
    assert connected is True and isinstance(last, float)
    assert channel.connected is False  # the socket ended
    assert channel.last_event_at == last
