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
    answered_text,
    callback_to_answer,
    parse_callback,
    question_link,
    render_question,
    text_reply_to_answer,
)
from switchboard.channels.telegram_api import Buttons, TelegramApi, TelegramError
from switchboard.core.models import Message, Question
from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import AlreadyAnswered, NotFound
from switchboard.core.snapshot import format_status, status_snapshot
from switchboard.orchestrator.agent import mark_user_message_handled
from switchboard.text import truncate

log = logging.getLogger(__name__)

MAX_BACKOFF = 60.0
DEFAULT_RETRY_AFTER = 5.0
MAX_RETRY_AFTER = 3600
# (text, id of its recorded user_to_orch messages row)
UserText = Callable[[str, str], Awaitable[None]]

OFFSET_KEY = "telegram.offset"
HELP = (
    "Write to me to talk to the orchestrator. Shortcuts: /status, /inbox, "
    "/stop <run_id>. Answer a question with its buttons or by replying to it."
)
ORCHESTRATOR_OFF = (
    "The orchestrator is off. Use /status, /inbox, /stop <run_id> or the web page."
)
INVALID_BUTTON = "That button is no longer valid."


def already_answered_text(q: Question) -> str:
    if q.status == "cancelled":
        return "This question was cancelled."
    return f"Already answered by {q.answered_by} via {q.answered_via}."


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
        self._queued: set[str] = set()  # messages rows waiting in the outbox

    # --- outgoing ------------------------------------------------------

    def post(
        self,
        text: str,
        *,
        buttons: Buttons | None = None,
        message_id: str | None = None,
        reply_to: int | None = None,
    ) -> None:
        if message_id is not None:
            self._queued.add(message_id)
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
        self._queue_question(self.core.get_question(question_id), None)

    def resend_undelivered(self) -> None:
        """Channel start step: the phone must get every pending question.

        The outbox is in memory, so a restart loses what was queued. Re-queue
        each pending question whose latest telegram row was never stamped with
        a Telegram message id; post the ones with no telegram row at all. Then
        re-queue the orchestrator's unsent replies (see
        Core.undelivered_messages for which ones).
        """
        for q in self.core.pending_questions():
            row = self.core.question_message(q.id, "telegram")
            if row is None:
                self._queue_question(q, None)
            elif row.external_id is None and row.id not in self._queued:
                self._queue_question(q, row)
        for message in self.core.undelivered_messages("orch_to_user", "telegram"):
            if message.id not in self._queued:
                self.post(
                    truncate(message.text, f"{self.base_url}/"), message_id=message.id
                )

    def _queue_question(self, q: Question, row: Message | None) -> None:
        try:
            run = self.core.get_run(q.run_id)
            task = self.core.get_task(run.task_id)
            rendered = render_question(q, run, task, self.base_url)
        except Exception:
            log.exception("could not render question %s", q.id)
            link = question_link(self.base_url, q.id)
            rendered = Rendered(f"New {q.kind} question: {link}", None)
        if row is None:
            try:
                row = self.core.record_message(
                    "core_to_user", "telegram", rendered.text, question_id=q.id
                )
            except Exception:
                # Still send: the phone must get the question even unrecorded.
                log.exception("could not record the message for question %s", q.id)
        self.post(
            rendered.text,
            buttons=rendered.buttons,
            message_id=row.id if row is not None else None,
        )

    async def send_one(self, item: Outgoing) -> None:
        try:
            await self._send(item)
        finally:
            if item.message_id is not None:
                self._queued.discard(item.message_id)

    async def _send(self, item: Outgoing) -> None:
        """Send with at most one message per min_interval; retry transient errors.

        A timeout may mean Telegram got the message after all, so a retry can
        duplicate it. That is acceptable: answers are compare-and-set.
        """
        delay = 1.0
        buttons = item.buttons
        while True:
            wait = self._last_sent + self.min_interval - self._monotonic()
            if wait > 0:
                await self._sleep(wait)
            try:
                result = await self.api.send_message(
                    self.chat_id,
                    item.text,
                    buttons=buttons,
                    reply_to=item.reply_to,
                )
            except TelegramError as exc:
                self._last_sent = self._monotonic()
                if not exc.retryable and buttons is not None:
                    # Too many buttons, a label too long...: the question text
                    # carries its web link, so send it once more without them.
                    log.error("Telegram rejected a question's buttons, sending "
                              "it without them: %s", exc)
                    buttons = None
                    continue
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
                self._stamp(item, result)
                return
            delay = min(delay * 2, MAX_BACKOFF)

    def _stamp(self, item: Outgoing, result: dict[str, Any]) -> None:
        if item.message_id is None:
            return
        try:
            self.core.set_message_external_id(
                item.message_id, str(result["message_id"])
            )
        except Exception:
            log.exception(
                "message %s was sent but could not record its Telegram id; "
                "a restart may send it again",
                item.message_id,
            )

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

    # --- incoming ------------------------------------------------------

    async def poll_once(self) -> int:
        stored = self.core.get_kv(OFFSET_KEY)
        updates = await self.api.get_updates(int(stored) if stored else None)
        for update in updates:
            try:
                await self.handle_update(update)
            except Exception as exc:
                # Exception text may quote the user's message: type + id only.
                log.error(
                    "Telegram update %s failed (%s); skipping it",
                    update.get("update_id"),
                    type(exc).__name__,
                )
                log.debug("Telegram update failure detail", exc_info=True)
            # Persist after each update: a restart must not replay handled ones.
            self.core.set_kv(OFFSET_KEY, str(int(update["update_id"]) + 1))
        return len(updates)

    async def poll_loop(self) -> None:
        delay = 1.0
        while True:
            try:
                await self.poll_once()
            except Exception as exc:
                log.warning("Telegram poll failed, retrying in %.0fs: %r", delay, exc)
                await self._sleep(delay)
                delay = min(delay * 2, MAX_BACKOFF)
            else:
                delay = 1.0

    def _from_operator(self, chat: Any, sender: Any) -> bool:
        """Must be the private chat with the bot, opened by the operator."""
        chat = chat or {}
        return (
            chat.get("type") == "private"
            and chat.get("id") == self.chat_id
            and (sender or {}).get("id") == self.chat_id
        )

    async def handle_update(self, update: dict[str, Any]) -> None:
        # Content is never logged for ignored updates, only the chat id.
        if (callback := update.get("callback_query")) is not None:
            chat = (callback.get("message") or {}).get("chat")
            if not self._from_operator(chat, callback.get("from")):
                log.warning(
                    "ignored a Telegram button press from chat %s",
                    (chat or {}).get("id"),
                )
                return
            await self._on_callback(callback)
        elif (message := update.get("message")) is not None:
            chat = message.get("chat")
            if not self._from_operator(chat, message.get("from")):
                log.warning(
                    "ignored a Telegram message from chat %s", (chat or {}).get("id")
                )
                return
            await self._on_message(message)

    def _web_hint(self, q: Question) -> str:
        return f"answer on the web page: {question_link(self.base_url, q.id)}"

    async def _on_callback(self, callback: dict[str, Any]) -> None:
        callback_id = str(callback.get("id", ""))
        try:
            note = await self._callback_note(callback)
        except Exception:
            log.exception("Telegram button press failed")
            note = "Something went wrong. Try the web page."
        await self._ack(callback_id, note)

    async def _callback_note(self, callback: dict[str, Any]) -> str:
        try:
            question_id, token = parse_callback(str(callback.get("data", "")))
            q = self.core.get_question(question_id)
        except (ValueError, NotFound):
            return INVALID_BUTTON
        try:
            answer, choice = callback_to_answer(q, token)
        except ValueError:
            try:
                text_reply_to_answer(q, "x")
            except ValueError:
                return self._web_hint(q)  # the agent's body is unusable
            return INVALID_BUTTON
        return await self._answer(q, answer, choice, callback.get("message"))

    async def _on_message(self, message: dict[str, Any]) -> None:
        text = str(message.get("text") or "").strip()
        if not text:
            return
        reply = message.get("reply_to_message")
        if reply is not None:
            row = self.core.message_by_external_id(
                "telegram", str(reply.get("message_id"))
            )
            if row is not None and row.question_id is not None:
                q = self.core.get_question(row.question_id)
                await self._on_reply(q, text, reply, int(message["message_id"]))
                return
        if text.startswith("/"):
            await self._command(text)
            return
        row = self.core.record_message("user_to_orch", "telegram", text)
        if self.on_user_text is None:
            # Answered here: an orchestrator enabled later must not replay it.
            try:
                mark_user_message_handled(self.core, self.core.message_rowid(row.id))
            except Exception:
                log.exception("could not mark message %s handled", row.id)
            self.post(ORCHESTRATOR_OFF)
            return
        # No await between recording and this call: the orchestrator's queue
        # stays in rowid order across producers (see Orchestrator).
        await self.on_user_text(text, row.id)

    async def _on_reply(
        self, q: Question, text: str, question_message: dict[str, Any], reply_id: int
    ) -> None:
        if q.status != "pending":
            self.post(already_answered_text(q), reply_to=reply_id)
            return
        try:
            answer = text_reply_to_answer(q, text)
        except ValueError:
            self.post(self._web_hint(q), reply_to=reply_id)
            return
        if answer is None:
            link = question_link(self.base_url, q.id)
            self.post(
                f"Use the buttons or the web page to answer this one: {link}",
                reply_to=reply_id,
            )
            return
        note = await self._answer(q, answer, text, question_message)
        if not note.startswith("✓"):
            self.post(note, reply_to=reply_id)

    async def _answer(
        self,
        q: Question,
        answer: dict[str, Any],
        choice: str,
        question_message: dict[str, Any] | None,
    ) -> str:
        """Answer through core (compare-and-set); return the note for the user."""
        try:
            await self.manager.answer(q.id, answer, via="telegram")
        except AlreadyAnswered as exc:
            return already_answered_text(exc.question)
        except ValueError as exc:
            return f"Invalid answer: {exc}"
        except (NotFound, RunClosed):
            return INVALID_BUTTON
        if question_message is not None:
            await self._mark_answered(int(question_message["message_id"]), q.id, choice)
        return f"✓ {choice}"

    async def _mark_answered(
        self, telegram_message_id: int, question_id: str, choice: str
    ) -> None:
        row = self.core.question_message(question_id, "telegram")
        original = row.text if row is not None else ""
        try:
            await self.api.edit_message_text(
                self.chat_id, telegram_message_id, answered_text(original, choice)
            )
        except (TelegramError, httpx.TransportError) as exc:
            log.warning("could not mark %s answered in Telegram: %r", question_id, exc)

    async def _ack(self, callback_id: str, text: str) -> None:
        try:
            # Telegram rejects callback answers over 200 characters.
            await self.api.answer_callback_query(callback_id, text[:200])
        except (TelegramError, httpx.TransportError) as exc:
            log.warning("could not answer a Telegram button press: %r", exc)

    async def _command(self, text: str) -> None:
        name, _, arg = text.partition(" ")
        name = name.split("@", 1)[0].lower()
        arg = arg.strip()
        if name == "/status":
            reply = format_status(status_snapshot(self.core))
        elif name == "/inbox":
            reply = self._inbox_text()
        elif name == "/stop" and arg:
            reply = await self._stop(arg)
        else:
            reply = HELP
        self.post(truncate(reply, f"{self.base_url}/"))

    async def _stop(self, run_id: str) -> str:
        try:
            before = self.core.get_run(run_id)
        except NotFound:
            return f"No run {run_id}."
        if before.status in ("done", "stopped"):
            return f"Run {run_id} is already stopped."
        try:
            run = await self.manager.stop(run_id)
        except NotFound:
            return f"No run {run_id}."
        except Exception:
            log.exception("could not stop %s", run_id)
            return f"Could not stop {run_id}."
        return f"Stopped {run.id}."

    def _inbox_text(self) -> str:
        pending = self.core.pending_questions()
        if not pending:
            return "No pending questions."
        lines = [f"{len(pending)} pending:"]
        for q in pending[:20]:
            run = self.core.get_run(q.run_id)
            task = self.core.get_task(run.task_id)
            link = question_link(self.base_url, q.id)
            lines.append(f"• {q.kind} — {task.title}: {link}")
        return "\n".join(lines)
