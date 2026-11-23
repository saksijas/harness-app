"""The Slack channel: Web API client, Socket Mode loop and catch-up.

Inbound is Socket Mode only (no public endpoint): an app-level token opens a
WebSocket, every envelope is acknowledged before it is handled, and only
mention events reach ``on_mention``. Outbound is the Web API with the bot
token. Tokens are never logged, never in a repr and never in an error.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

import httpx

from switchboard.pr_review.grammar import mentions_bot

_LOGGER = logging.getLogger("switchboard.slack")
SLACK_API: Final = "https://slack.com/api/"
BACKOFF_START: Final = 1.0
BACKOFF_MAX: Final = 60.0
RECV_TIMEOUT: Final = 5.0


class SlackError(Exception):
    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class SlackEvent:
    channel: str
    ts: str
    user: str
    text: str
    thread_ts: str | None = None
    type: str = "app_mention"


# -- Web API -----------------------------------------------------------------


class SlackTransport(Protocol):
    async def call(
        self, method: str, token: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]: ...


def _form(payload: Mapping[str, Any]) -> dict[str, str]:
    def text(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    return {key: text(value) for key, value in payload.items() if value is not None}


@dataclass
class HttpxSlackTransport:
    timeout_s: float = 20.0
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    async def call(
        self, method: str, token: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        return (await self.call_with_headers(method, token, payload))[0]

    # 090 Task 4: the reply's headers too (auth.test's x-oauth-scopes)
    async def call_with_headers(
        self, method: str, token: str, payload: Mapping[str, Any]
    ) -> tuple[dict[str, Any], Mapping[str, str]]:
        async with httpx.AsyncClient(timeout=self.timeout_s) as client:
            for _attempt in range(3):
                try:
                    # Form-encoded: read methods reject a JSON body.
                    response = await client.post(
                        SLACK_API + method,
                        headers={"Authorization": f"Bearer {token}"},
                        data=_form(payload),
                    )
                except httpx.HTTPError as error:
                    raise SlackError(
                        f"{method}: {type(error).__name__}", retryable=True
                    ) from None
                if response.status_code == 429:
                    try:
                        wait = float(response.headers.get("Retry-After", "1"))
                    except ValueError:
                        wait = 1.0
                    await self.sleep(min(wait, 30.0))
                    continue
                if response.status_code >= 500:
                    raise SlackError(
                        f"{method}: HTTP {response.status_code}", retryable=True
                    )
                try:
                    data = response.json()
                except ValueError:
                    raise SlackError(
                        f"{method}: non-JSON response", retryable=True
                    ) from None
                if not isinstance(data, dict):
                    raise SlackError(f"{method}: unexpected response", retryable=False)
                return data, response.headers
        raise SlackError(f"{method}: rate limited", retryable=True)

    # end 090 Task 4


_RETRYABLE = ("ratelimited", "internal_error", "fatal_error", "service_unavailable")


class SlackApi:
    def __init__(self, token: str, transport: SlackTransport | None = None) -> None:
        self._token = token
        self._transport = transport or HttpxSlackTransport()

    def __repr__(self) -> str:
        return "SlackApi(token=***)"

    async def call(self, method: str, **payload: Any) -> dict[str, Any]:
        data = await self._transport.call(method, self._token, payload)
        if not data.get("ok"):
            code = str(data.get("error") or "unknown_error")
            # already_reacted / no_reaction are the idempotent outcomes.
            if code in ("already_reacted", "no_reaction"):
                return data
            raise SlackError(f"{method}: {code}", retryable=code in _RETRYABLE)
        return data

    async def history(self, channel: str, oldest: float) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        cursor: str | None = None
        for _page in range(10):
            payload: dict[str, Any] = {
                "channel": channel,
                "oldest": f"{oldest:.6f}",
                "limit": 200,
            }
            if cursor:
                payload["cursor"] = cursor
            data = await self.call("conversations.history", **payload)
            messages.extend(
                m for m in data.get("messages") or [] if isinstance(m, dict)
            )
            cursor = (data.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor:
                break
        return messages


# -- Socket Mode ---------------------------------------------------------------


class SocketConnection(Protocol):
    async def recv(self) -> str | bytes: ...
    async def send(self, message: str) -> None: ...
    async def close(self) -> None: ...


async def _websocket_connect(url: str) -> SocketConnection:
    from websockets.asyncio.client import connect

    return await connect(url, open_timeout=20, close_timeout=5, max_size=2**22)


class SocketClosed(Exception):
    """The socket ended; ``final`` when the peer will send nothing more (tests)."""

    def __init__(self, final: bool = False) -> None:
        super().__init__("socket closed")
        self.final = final


class SlackChannel:
    def __init__(
        self,
        app_token: str,
        bot_token: str,
        on_mention: Callable[[SlackEvent], Awaitable[None]],
        *,
        transport: SlackTransport | None = None,
        connect: Callable[[str], Awaitable[SocketConnection]] = _websocket_connect,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._app = SlackApi(app_token, transport)
        self._bot = SlackApi(bot_token, transport)
        self._on_mention = on_mention
        self._connect = connect
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None
        self._bot_user: str | None = None
        #: 077 F2: the Socket Mode connection is open, and when (epoch
        #: seconds) its last message arrived (any envelope, hello included).
        self.connected = False
        self.last_event_at: float | None = None

    def __repr__(self) -> str:
        return "SlackChannel(tokens=***)"

    # -- lifecycle ---------------------------------------------------------------

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="slack-socket")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    # -- outbound ----------------------------------------------------------------

    async def bot_user_id(self) -> str:
        if self._bot_user is None:
            self._bot_user = str(
                (await self._bot.call("auth.test")).get("user_id") or ""
            )
        return self._bot_user

    async def display_name(self, user_id: str) -> str:
        """The user's Slack display name, or the id when it cannot be read."""

        try:
            user = (await self._bot.call("users.info", user=user_id)).get("user") or {}
        except SlackError:
            return user_id
        profile = user.get("profile") or {}
        return str(
            profile.get("display_name")
            or profile.get("real_name")
            or user.get("name")
            or user_id
        )

    async def reply(self, channel: str, thread_ts: str | None, text: str) -> str:
        payload: dict[str, Any] = {
            "channel": channel,
            "text": text,
            "unfurl_links": False,
        }
        if thread_ts:
            payload["thread_ts"] = thread_ts
        return str(
            (await self._bot.call("chat.postMessage", **payload)).get("ts") or ""
        )

    async def react(self, channel: str, ts: str, name: str) -> None:
        await self._bot.call("reactions.add", channel=channel, timestamp=ts, name=name)

    async def unreact(self, channel: str, ts: str, name: str) -> None:
        await self._bot.call(
            "reactions.remove", channel=channel, timestamp=ts, name=name
        )

    async def catch_up(
        self, channels: Sequence[str], hours: float, *, now: float | None = None
    ) -> list[SlackEvent]:
        """Mentions of the bot from the last ``hours`` hours, oldest first. The
        caller drops those its journal has already seen."""

        if hours <= 0:
            return []
        oldest = (time.time() if now is None else now) - hours * 3600
        bot = await self.bot_user_id()
        found: list[SlackEvent] = []
        for channel in channels:
            try:
                messages = await self._bot.history(channel, oldest)
            except SlackError as error:
                _LOGGER.warning("catch-up of %s failed: %s", channel, error)
                continue
            for message in sorted(messages, key=lambda m: str(m.get("ts"))):
                text = str(message.get("text") or "")
                if message.get("bot_id") or message.get("subtype"):
                    continue
                if not mentions_bot(text, bot):
                    continue
                found.append(self._event({**message, "channel": channel}))
        return found

    # -- Socket Mode ---------------------------------------------------------------

    @staticmethod
    def _event(event: Mapping[str, Any]) -> SlackEvent:
        thread = event.get("thread_ts")
        return SlackEvent(
            channel=str(event.get("channel") or ""),
            ts=str(event.get("ts") or ""),
            user=str(event.get("user") or ""),
            text=str(event.get("text") or ""),
            thread_ts=str(thread) if thread else None,
            type="app_mention",
        )

    async def _run(self) -> None:
        backoff = BACKOFF_START
        while True:
            try:
                url = (await self._app.call("apps.connections.open")).get("url")
                if not isinstance(url, str) or not url.startswith("wss://"):
                    raise SlackError("no socket url", retryable=True)
                connection = await self._connect(url)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                _LOGGER.warning("slack socket connect failed: %s", type(error).__name__)
                await self._sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
                continue
            backoff = BACKOFF_START
            self.connected = True
            try:
                if not await self._serve(connection):
                    return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # Any failure of one connection cycle (a failed ack, a dropped
                # recv, a bug) is logged by type and ends in a backoff and a
                # reconnect: only stop() ends the loop.
                _LOGGER.warning("slack socket cycle failed: %s", type(error).__name__)
                await self._sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
            finally:
                self.connected = False
                with contextlib.suppress(Exception):
                    await connection.close()

    async def _serve(self, connection: SocketConnection) -> bool:
        """Read until the socket ends. False: stop for good."""

        while True:
            try:
                raw = await asyncio.wait_for(connection.recv(), RECV_TIMEOUT)
            except TimeoutError:
                continue
            except SocketClosed as closed:
                return not closed.final
            except asyncio.CancelledError:
                raise
            # any other recv error propagates to _run's backoff-and-reconnect
            self.last_event_at = time.time()
            try:
                envelope = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(envelope, dict):
                continue
            if envelope.get("envelope_id"):
                await connection.send(
                    json.dumps({"envelope_id": envelope["envelope_id"]})
                )
            kind = envelope.get("type")
            if kind == "disconnect":
                return True
            if kind != "events_api":
                continue
            event = (envelope.get("payload") or {}).get("event")
            if not isinstance(event, dict):
                continue
            if event.get("type") != "app_mention":
                continue
            if event.get("bot_id") or event.get("subtype") or not event.get("user"):
                continue
            try:
                await self._on_mention(self._event(event))
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # The type only: a traceback can carry the message's text.
                _LOGGER.warning(
                    "slack mention handler failed: %s", type(error).__name__
                )
