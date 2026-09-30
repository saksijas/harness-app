"""Telegram channel: questions out with buttons, answers and chat back in."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from switchboard.channels.render import (
    Rendered,
    question_link,
    render_question,
)
from switchboard.channels.telegram_api import Buttons, TelegramApi, TelegramError
from switchboard.core.runs import RunManager
from switchboard.text import truncate

log = logging.getLogger(__name__)

MAX_BACKOFF = 60.0
DEFAULT_RETRY_AFTER = 5.0
MAX_RETRY_AFTER = 3600
UserText = Callable[[str], Awaitable[None]]


def retry_delay(value: Any) -> float:
    """Telegram's retry_after as seconds; a sane default when missing/malformed."""
    try:
        seconds = int(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_RETRY_AFTER
    if isinstance(value, bool) or not 0 < seconds <= MAX_RETRY_AFTER:
        return DEFAULT_RETRY_AFTER
    return float(seconds)


@dataclass(frozen=True)
class Outgoing:
    text: str
    buttons: Buttons | None = None
    message_id: str | None = None  # messages row to stamp with Telegram's id
    reply_to: int | None = None


class TelegramChannel:
    def __init__(
        self,
        manager: RunManager,
        api: TelegramApi,
        *,
        chat_id: int,
        base_url: str,
        on_user_text: UserText | None = None,
        min_interval: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.manager = manager
        self.core = manager.core
        self.api = api
        self.chat_id = chat_id
        self.base_url = base_url.rstrip("/")
        self.on_user_text = on_user_text
        self.min_interval = min_interval
        self._sleep = sleep
        self._monotonic = monotonic
        self._outbox: asyncio.Queue[Outgoing] = asyncio.Queue()
        self._last_sent = float("-inf")

    # --- outgoing ------------------------------------------------------

    def post(
        self,
        text: str,
        *,
        buttons: Buttons | None = None,
        message_id: str | None = None,
        reply_to: int | None = None,
    ) -> None:
        self._outbox.put_nowait(Outgoing(text, buttons, message_id, reply_to))

    async def send_to_user(self, text: str) -> None:
        """A message from the orchestrator to me: recorded, then queued."""
        row = self.core.record_message("orch_to_user", "telegram", text)
        self.post(truncate(text, f"{self.base_url}/"), message_id=row.id)

    async def listener(self, kind: str, data: dict[str, Any]) -> None:
        """RunManager listener. Never raises: it runs inside RunManager.question."""
        if kind != "question":
            return
        try:
            self.post_question(data["question_id"])
        except Exception:
            log.exception("could not queue question %s for Telegram", data)

    def post_question(self, question_id: str) -> None:
        q = self.core.get_question(question_id)
        try:
            run = self.core.get_run(q.run_id)
            task = self.core.get_task(run.task_id)
            rendered = render_question(q, run, task, self.base_url)
        except Exception:
            log.exception("could not render question %s", q.id)
            link = question_link(self.base_url, q.id)
            rendered = Rendered(f"New {q.kind} question: {link}", None)
        row = self.core.record_message(
            "core_to_user", "telegram", rendered.text, question_id=q.id
        )
        self.post(rendered.text, buttons=rendered.buttons, message_id=row.id)

    async def send_one(self, item: Outgoing) -> None:
        """Send with at most one message per min_interval; retry transient errors."""
        delay = 1.0
        while True:
            wait = self._last_sent + self.min_interval - self._monotonic()
            if wait > 0:
                await self._sleep(wait)
            try:
                result = await self.api.send_message(
                    self.chat_id,
                    item.text,
                    buttons=item.buttons,
                    reply_to=item.reply_to,
                )
            except TelegramError as exc:
                self._last_sent = self._monotonic()
                if not exc.retryable:
                    log.error("Telegram rejected a message, dropping it: %s", exc)
                    return
                log.warning("Telegram send failed, retrying: %s", exc)
                pause = retry_delay(exc.retry_after) if exc.status == 429 else delay
                await self._sleep(max(pause, delay))
            except httpx.TransportError as exc:
                log.warning("Telegram unreachable, retrying in %.0fs: %r", delay, exc)
                await self._sleep(delay)
            else:
                self._last_sent = self._monotonic()
                if item.message_id is not None:
                    self.core.set_message_external_id(
                        item.message_id, str(result["message_id"])
                    )
                return
            delay = min(delay * 2, MAX_BACKOFF)

    async def send_loop(self) -> None:
        while True:
            item = await self._outbox.get()
            try:
                await self.send_one(item)
            except Exception:
                log.exception("Telegram send failed; message dropped")

    async def flush(self) -> None:
        """Send everything queued right now, in order (tests)."""
        while not self._outbox.empty():
            await self.send_one(self._outbox.get_nowait())
