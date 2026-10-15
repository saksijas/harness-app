"""Telegram channel: questions out with buttons, answers and chat back in."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta  # P1 Task 10
from typing import Any

import httpx

from switchboard.channels import (
    approval_cards,  # chat approvals
    grants_telegram,  # yolo mode
)
from switchboard.channels.render import (
    DashboardOnly,  # M4 Task 9
    HooksDashboardOnly,  # M4R final fix P
    NeedsText,  # M4 Task 9
    Rendered,
    answered_text,
    callback_to_answer,
    operator_facing,  # M4 Task 9
    parse_callback,
    question_link,
    render_question,
    render_workflow_question,  # M4 Task 9
    task_link,  # M4 Task 9
    text_reply_to_answer,
)
from switchboard.channels.telegram_api import Buttons, TelegramApi, TelegramError
from switchboard.core import (
    approvals,  # chat approvals
    grants,  # yolo mode
)
from switchboard.core.models import Message, Question, agent_title  # P2b Final
from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import AlreadyAnswered, NotFound
from switchboard.core.snapshot import format_status, status_snapshot
from switchboard.helpers import proposals as helper_proposals  # P2c Task 5
from switchboard.orchestrator.agent import mark_user_message_handled
from switchboard.text import truncate
from switchboard.workflow import exfil_scan  # M4S final fix A
from switchboard.workflow import questions as wq  # M4 Task 9

# M4 Task 9
STALE_PLAN = (
    "This plan was replaced by a newer version: open the plan in the dashboard."
)
# end M4 Task 9

log = logging.getLogger(__name__)

MAX_BACKOFF = 60.0
DEFAULT_RETRY_AFTER = 5.0
MAX_RETRY_AFTER = 3600
# (text, id of its recorded user_to_orch messages row)
UserText = Callable[[str, str], Awaitable[None]]

OFFSET_KEY = "telegram.offset"
# P1 Task 10
LAST_OPERATOR_KEY = "telegram.last_operator_at"
DIGEST_WINDOW = timedelta(hours=24)
# end P1 Task 10
# yolo mode: both name /grants (channels/grants_telegram.py).
HELP = (
    "Write to me to talk to the orchestrator. Shortcuts: /status, /inbox, "
    "/stop <run_id>, /grants, /watch <PR>, /watches. Answer a question with its "
    "buttons or by replying to it."
)
ORCHESTRATOR_OFF = (
    "The orchestrator is off. Use /status, /inbox, /stop <run_id>, /grants or the "
    "web page."
)
INVALID_BUTTON = "That button is no longer valid."
# M4S final fix A (C1): every message leaves through `post`, and many carry
# agent text (orchestrator replies, workers' questions, plan summaries,
# packets). One the secret-class scan flags is withheld: Telegram gets a
# notice with the redacted findings and the dashboard link (where the
# recorded original is), never the text, and no buttons (nobody answers a
# question unseen). The Rule-of-Two probe checks `outgoing` itself.
WITHHELD = (
    "[switchboard] Possible secret or data leak: a message was withheld from "
    "Telegram ({found}). Read it on the dashboard: {link}"
)
TELEGRAM_LABEL = "(Telegram message)"


def outgoing(
    text: str, buttons: Buttons | None, base_url: str
) -> tuple[str, Buttons | None]:
    """What Telegram gets for `text`: itself, or the withheld notice."""
    scan = exfil_scan.scan_published([(TELEGRAM_LABEL, text)])
    if not scan.findings:
        return text, buttons
    kinds = ", ".join(sorted({f.kind for f in scan.findings}))
    n = len(scan.findings)
    found = f"{n} finding{'' if n == 1 else 's'}: {kinds}"
    return WITHHELD.format(found=found, link=f"{base_url.rstrip('/')}/"), None


# end M4S final fix A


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
    edit_of: int | None = None  # chat approvals: edit this Telegram message
    # chat approvals: collapse this question's messages when the outbox gets
    # here (after the answer's audit trail is written)
    collapse_of: str | None = None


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
        # chat approvals: questions whose own message a tap is marking now,
        # and the batches posted (id -> (members, messages row id)).
        self._tapping: set[str] = set()
        self._batches: dict[str, tuple[list[str], str | None]] = {}
        self._batch_rows: set[str] = set()  # messages rows of batch messages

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
        text, buttons = outgoing(text, buttons, self.base_url)  # M4S final fix A
        self._outbox.put_nowait(Outgoing(text, buttons, message_id, reply_to))

    async def send_to_user(self, text: str, kind: str | None = None) -> None:
        """A message from the orchestrator to me: recorded, then queued."""
        row = self.core.record_message("orch_to_user", "telegram", text, kind=kind)
        self.post(truncate(text, f"{self.base_url}/"), message_id=row.id)

    async def listener(self, kind: str, data: dict[str, Any]) -> None:
        """RunManager listener. Never raises: it runs inside RunManager.question."""
        # P1 Task 6: a runtime's accounts are all at their limit (one notice
        # per episode; the text is Core's own).
        if kind == "capacity_out":
            try:
                text = str(data["text"])
                row = self.core.record_message("core_to_user", "telegram", text)
                self.post(text, message_id=row.id)
            except Exception:
                log.exception("could not post the provider-out notice %s", data)
            return
        # end P1 Task 6
        # yolo mode: a grant proposal, with its Grant / 1 hour / No buttons.
        if kind == "grant_proposed":
            try:
                g = grants.get(self.core, data["grant_id"])
                text, buttons = grants_telegram.proposal_message(g)
                row = self.core.record_message("core_to_user", "telegram", text)
                self.post(text, buttons=buttons, message_id=row.id)
            except Exception:
                log.exception("could not post grant proposal %s", data)
            return
        # end yolo mode
        # P2c Task 5: an `implement` proposal, with its Start / Dismiss buttons.
        if kind == "helper_proposed":
            try:
                self._post_proposal(str(data["helper_id"]))
            except Exception:
                log.exception("could not post helper proposal %s", data)
            return
        # end P2c Task 5
        # chat approvals: a card answered anywhere collapses here; an
        # "Always allow" posts its confirmation line.
        if kind == "question_answered":
            self._outbox.put_nowait(Outgoing("", collapse_of=str(data["question_id"])))
            return
        if kind == "approval_always":
            try:
                text = str(data.get("text", ""))
                row = self.core.record_message("core_to_user", "telegram", text)
                self.post(text, message_id=row.id)
            except Exception:
                log.exception("could not post an Always allow line %s", data)
            return
        # end chat approvals
        # M4 Task 9; M4 Task 13a: an escalated routine question is posted
        # now (post_question skips one that is not escalated, D15).
        if kind not in ("question", "workflow_question", "question_escalated"):
            return
        try:
            # chat approvals: a permission question joining a group is
            # posted as one batch message
            if kind == "question" and self._post_batch(data["question_id"]):
                return
            # end chat approvals
            self.post_question(data["question_id"])
        except Exception:
            log.exception("could not queue question %s for Telegram", data)

    # chat approvals ------------------------------------------------------

    def _post_batch(self, question_id: str) -> bool:
        """Post one batch message when this permission question shares its
        group with others still waiting; False to post it alone."""
        q = self.core.get_question(question_id)
        if not approvals.is_card(q):
            return False
        mine = approvals.card(self.manager, q)
        if mine.group is None:
            return False
        members = [
            c for c in approvals.pending_cards(self.manager) if c.group == mine.group
        ][: approvals.MAX_GROUP]
        if len(members) < 2 or members[-1].question_id != q.id:
            return False
        ids = [c.question_id for c in members]
        bid = approvals.save_batch(self.manager, ids)
        rendered = approval_cards.render_batch(members, bid, self.base_url)
        row = self.core.record_message(
            "core_to_user", "telegram", rendered.text, question_id=q.id
        )
        self._batches[bid] = (ids, row.id)
        self._batch_rows.add(row.id)
        self.post(rendered.text, buttons=rendered.buttons, message_id=row.id)
        return True

    def _collapse(self, question_id: str) -> None:
        """Edit the Telegram messages that show this question once it is
        answered (on any surface): its own card, and a batch whose members
        are all answered now."""
        q = self.core.get_question(question_id)
        if not approvals.is_card(q) or q.status == "pending":
            return
        _, line, _ = approvals.outcome(self.manager, q)
        row = self.core.question_message(q.id, "telegram")
        batch_rows = self._batch_rows
        if (
            row is not None
            and row.external_id is not None
            and row.id not in batch_rows
            and q.id not in self._tapping
        ):
            self._edit(int(row.external_id), answered_text(row.text, line))
        for bid, (ids, row_id) in list(self._batches.items()):
            if q.id not in ids or row_id is None:
                continue
            members = [self.core.get_question(i) for i in ids]
            if any(m.status == "pending" for m in members):
                continue
            lines = {approvals.outcome(self.manager, m)[1] for m in members}
            summary = lines.pop() if len(lines) == 1 else "all answered"
            batch_row = self.core.get_message(row_id)
            del self._batches[bid]
            if batch_row.external_id is not None:
                note = f"{len(members)} requests: {summary}"
                self._edit(
                    int(batch_row.external_id), answered_text(batch_row.text, note)
                )

    def _edit(self, telegram_message_id: int, text: str) -> None:
        text, _ = outgoing(text, None, self.base_url)  # M4S final fix A
        self._outbox.put_nowait(Outgoing(text, edit_of=telegram_message_id))

    async def _batch_note(self, data: str) -> str:
        try:
            bid, action = approval_cards.parse_batch(data)
            ids = approvals.load_batch(self.manager, bid)
        except ValueError:
            return INVALID_BUTTON
        pending = [
            i for i in ids if self.core.get_question(i).status == "pending"
        ]  # fmt: skip
        if not pending:
            return "These requests are already answered."
        if action == "a":
            out = await approvals.answer_many(
                self.manager, pending, True, via="telegram"
            )
            n = len(out["answered"])
            return f"✓ Allowed {n} request{'s' if n != 1 else ''}"
        if action == "r":
            for i in pending:
                self._queue_question(self.core.get_question(i), None)
            return f"Posted {len(pending)} requests one by one below."
        return await self._always(pending[0])

    async def _always(self, question_id: str) -> str:
        try:
            _, _, text = await approvals.always_allow(
                self.manager, question_id, via="telegram"
            )
        except (approvals.ApprovalError, grants.GrantError) as exc:
            return str(exc)
        return f"✓ {text}"

    # end chat approvals

    def post_question(self, question_id: str) -> None:
        q = self.core.get_question(question_id)
        if not operator_facing(q):  # M4 Task 9: D15, only once escalated
            return
        # M4 Task 13a: posted once (a repeated notice finds its row).
        if q.kind == "routine" and self.core.question_message(q.id, "telegram"):
            return
        # end M4 Task 13a
        self._queue_question(q, None)

    # M4 Task 9
    def notice(self, text: str) -> None:
        """A Core notice to the operator (M4: only "PR opened", D15): recorded
        first, so a restart re-sends it (resend_undelivered)."""
        row = self.core.record_message("core_to_user", "telegram", text)
        self.post(truncate(text, f"{self.base_url}/"), message_id=row.id)

    def post_recorded(self, message_id: str) -> None:
        """Queue a core_to_user row Core wrote in its own transaction (plan
        review I10: the "PR opened" row deliver_tx writes). A row already
        queued or already stamped is not queued again."""
        if message_id in self._queued:
            return
        row = self.core.get_message(message_id)
        if row.external_id is None:
            self.post(truncate(row.text, f"{self.base_url}/"), message_id=row.id)

    # end M4 Task 9

    def resend_undelivered(self) -> None:
        """Channel start step: the phone must get every pending question.

        The outbox is in memory, so a restart loses what was queued. Re-queue
        each pending question whose latest telegram row was never stamped with
        a Telegram message id; post the ones with no telegram row at all. Then
        re-queue the orchestrator's unsent replies (see
        Core.undelivered_messages for which ones).
        """
        # M4 Task 9: run and workflow questions (plan review I10); a routine
        # question nobody escalated is not the operator's (D15).
        for q in self.core.all_pending_questions():
            if not operator_facing(q):
                continue
            # end M4 Task 9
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
        # M4 Task 9: Core notices ("PR opened") never sent; question rows are
        # the pending-question loop's.
        for message in self.core.undelivered_messages("core_to_user", "telegram"):
            if message.question_id is None and message.id not in self._queued:
                self.post(
                    truncate(message.text, f"{self.base_url}/"), message_id=message.id
                )
        # end M4 Task 9

    def _queue_question(self, q: Question, row: Message | None) -> None:
        try:
            # M4 Task 9: a workflow question has no run.
            if q.run_id is None:
                task = wq.task_of(self.core, q)
                rendered = render_workflow_question(q, task, self.base_url)
            # chat approvals: a permission question is an approval card
            elif approvals.is_card(q):
                card = approvals.card(self.manager, q)
                rendered = approval_cards.render_card(card, self.base_url)
            # end chat approvals
            else:
                run = self.core.get_run(q.run_id)
                task = self.core.get_task(run.task_id)
                rendered = render_question(q, run, task, self.base_url)
            # end M4 Task 9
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
        # chat approvals: an edit (a card collapsing) is tried once
        if item.collapse_of is not None:
            try:
                self._collapse(item.collapse_of)
            except Exception:
                log.exception("could not collapse %s on Telegram", item.collapse_of)
            return
        if item.edit_of is not None:
            try:
                await self.api.edit_message_text(self.chat_id, item.edit_of, item.text)
            except (TelegramError, httpx.TransportError) as exc:
                log.warning("could not edit Telegram message %s: %r", item.edit_of, exc)
            return
        # end chat approvals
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
        # yolo mode: grant buttons (`g:`), never a question's
        data = str(callback.get("data", ""))
        # P2c Task 5: proposal buttons (`hp:`), validated in the handler
        if helper_proposals.is_button(data):
            return await helper_proposals.handle_button(
                self.manager.workflow_guard, data
            )
        # end P2c Task 5
        # P2 Task 4: PR watch buttons (`pw:`)
        if data.startswith("pw:"):
            return await self._watch_button(data)
        # end P2 Task 4
        if grants_telegram.is_grant_button(data):
            return await grants_telegram.handle_button(self.manager, data)
        # end yolo mode
        # chat approvals: a batch's buttons (`b:`)
        if approval_cards.is_batch_button(data):
            return await self._batch_note(data)
        # end chat approvals
        try:
            question_id, token = parse_callback(str(callback.get("data", "")))
            q = self.core.get_question(question_id)
        except (ValueError, NotFound):
            return INVALID_BUTTON
        # chat approvals: a card's "Always allow" (`a:<id>:w`)
        if token == "w" and approvals.is_card(q):
            return await self._always(q.id)
        # end chat approvals
        # M4b final fix 6: a workflow question's kind picks its labels
        # ("Cancel review" for a stack review).
        workflow = None
        if q.workflow_id is not None:
            try:
                workflow = wq.task_of(self.core, q).workflow
            except NotFound:
                workflow = None
        try:
            answer, choice = callback_to_answer(q, token, workflow)
        # M4 Task 9: plan-gate buttons that answer nothing.
        except NeedsText:
            return "Reply to this message with what to change."
        # M4R final fix P (security review 4): Allow of a hook_config question.
        except HooksDashboardOnly:
            link = question_link(self.base_url, q.id)
            return f"Review and allow these hooks on the dashboard. {link}"
        # end M4R final fix P
        except DashboardOnly:
            link = str(q.body.get("plan_url") or "")
            return f"Editing is in the dashboard only. {link}".strip()
        # end M4 Task 9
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
        # P1 Task 10: the digest goes out before the reply to this message.
        name = text.split(" ", 1)[0].split("@", 1)[0].lower()
        self._digest_if_back(name if text.startswith("/") else None)
        # end P1 Task 10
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
        # chat approvals: this tap marks its own message (below), so the
        # answered-anywhere collapse skips it
        if question_message is not None:
            self._tapping.add(q.id)
        try:
            await self.manager.answer(q.id, answer, via="telegram")
        except AlreadyAnswered as exc:
            return already_answered_text(exc.question)
        except wq.StaleAnswer:  # M4 Task 9
            return STALE_PLAN
        except ValueError as exc:
            return f"Invalid answer: {exc}"
        except (NotFound, RunClosed):
            return INVALID_BUTTON
        finally:
            self._tapping.discard(q.id)  # chat approvals
        if question_message is not None:
            # chat approvals: a card collapses to the same line as on the web
            mark = choice
            if approvals.is_card(q):
                answered = self.core.get_question(q.id)
                mark = approvals.outcome(self.manager, answered)[1] or choice
            # end chat approvals
            await self._mark_answered(int(question_message["message_id"]), q.id, mark)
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
        # yolo mode
        elif name == "/grants":
            text, buttons = grants_telegram.list_message(self.manager)
            self.post(truncate(text, f"{self.base_url}/"), buttons=buttons or None)
            return
        # end yolo mode
        # P2 Task 4
        elif name == "/watch":
            reply = self._watch(arg)
        elif name == "/watches":
            reply = self._watches()
        # end P2 Task 4
        # P1 Task 7
        elif name == "/backlog":
            reply = self._backlog(arg)
        # end P1 Task 7
        # P1 Task 10
        elif name == "/report":
            reply = self._report(arg)
        elif name == "/digest":
            reply = self._digest_text(self._now() - DIGEST_WINDOW)
        # end P1 Task 10
        else:
            reply = HELP
        self.post(truncate(reply, f"{self.base_url}/"))

    # P2c Task 5
    def _post_proposal(self, helper_id: str) -> None:
        """Record and post a proposal's notice (Core's text, render.py)."""
        from switchboard.channels.render import helper_proposal
        from switchboard.helpers import store as helper_store

        row = helper_store.get(self.core.conn, helper_id)
        if row is None or row.child_task_id is None:
            return
        rendered = helper_proposal(
            self.core.get_task(row.parent_task_id),
            self.core.get_task(row.child_task_id),
            row.id,
            self.base_url,
        )
        text = truncate(rendered.text, f"{self.base_url}/")
        msg = self.core.record_message("core_to_user", "telegram", text)
        self.post(text, buttons=rendered.buttons, message_id=msg.id)

    # end P2c Task 5
    # P2 Task 4: /watch <url|o/r#n>, /watches and the notices' `pw:` buttons.
    def _watch(self, arg: str) -> str:
        from switchboard.prwatch import actions

        if not arg:
            return "Use /watch <PR URL or owner/repo#12>."
        try:
            w, new = actions.watch(
                self.core, self.manager.config.settings.pr_watch, arg.split()[0]
            )
        except actions.ActionError as exc:
            return str(exc)
        verb = "Watching" if new else "Already watching"
        return f"{verb} {w.slug}#{w.number} ({w.id})."

    def _watches(self) -> str:
        from switchboard.prwatch import actions, store

        rows = store.live_watches(self.core.conn)
        if not rows:
            return "No PRs are being watched. /watch <PR> starts one."
        shown = rows[:20]
        text = "\n".join(actions.line(self.core, w) for w in shown)
        more = f"\n+{len(rows) - len(shown)} more" if len(rows) > len(shown) else ""
        return f"Watching {len(rows)} PR(s):\n{text}{more}"

    async def _watch_button(self, data: str) -> str:
        from switchboard.prwatch import actions

        return await actions.handle_button(
            self.core, self.manager.workflow_guard, data
        )

    # end P2 Task 4
    # P1 Task 10: /report <task>, /digest, and the digest when the operator
    # comes back after `digest_after_silence_hours` of silence (roadmap 001b).
    def _now(self) -> datetime:
        return self.core.clock().astimezone(UTC)

    def _report(self, arg: str) -> str:
        from switchboard.report import render
        from switchboard.report.model import build_task_report

        if not arg:
            return "Use /report <task id>."
        try:
            rep = build_task_report(self.core, arg.split()[0])
        except NotFound:
            return f"No task {arg.split()[0]}."
        return render.render_telegram_report(rep, self.base_url)

    def _digest_text(self, since: datetime) -> str:
        from switchboard.report import render
        from switchboard.report.digest import build_digest

        digest = build_digest(self.core, since, self._now())
        return render.render_telegram_digest(digest, self.base_url)

    def _note_operator(self) -> datetime | None:
        """Record that the operator is here now; when they were last here
        and the silence is long enough, the digest of the time since."""
        now = self._now()
        stored = self.core.get_kv(LAST_OPERATOR_KEY)
        self.core.set_kv(LAST_OPERATOR_KEY, now.isoformat(timespec="seconds"))
        if stored is None:
            return None
        last = datetime.fromisoformat(stored)
        hours = self.manager.config.settings.digest_after_silence_hours
        return last if now - last >= timedelta(hours=hours) else None

    def _digest_if_back(self, command: str | None) -> None:
        try:
            since = self._note_operator()
            if since is None or command == "/digest":
                return
            from switchboard.report import render
            from switchboard.report.digest import build_digest

            digest = build_digest(self.core, since, self._now())
            if not render.is_empty(digest):
                self.post(render.render_telegram_digest(digest, self.base_url))
        except Exception:  # the operator's message is handled regardless
            log.exception("digest on return failed; handling the message")

    # end P1 Task 10
    # P1 Task 7: /backlog lists the spare-quota backlog; `/backlog add <repo>
    # <prompt>` adds one with the mode's default persona.
    def _backlog(self, arg: str) -> str:
        from switchboard.jobs import backlog

        verb, _, rest = arg.partition(" ")
        if verb.lower() == "add":
            repo, _, prompt = rest.strip().partition(" ")
            try:
                self.manager.config.repo(repo)
            except KeyError:
                return f"Unknown repo {repo!r}. Use /backlog add <repo> <prompt>."
            try:
                item = backlog.add(
                    self.core, repo, backlog.DEFAULT_PERSONA, prompt
                )
            except backlog.BacklogError as exc:
                return f"{exc}. Use /backlog add <repo> <prompt>."
            return f"Added {item.id} at position {item.position}."
        rows = backlog.items(self.core)
        if not rows:
            return "The backlog is empty. /backlog add <repo> <prompt> adds one."
        shown = rows[: backlog.TELEGRAM_ROWS_MAX]
        more = len(rows) - len(shown)
        lines = [backlog.shown(i) for i in shown]
        return "Backlog:\n" + "\n".join(lines) + (f"\n+{more} more" if more else "")

    # end P1 Task 7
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
        # M4 Task 9: workflow questions too; routine ones only once escalated.
        pending = [q for q in self.core.all_pending_questions() if operator_facing(q)]
        if not pending:
            return "No pending questions."
        lines = [f"{len(pending)} pending:"]
        for q in pending[:20]:
            if q.run_id is None:
                task = wq.task_of(self.core, q)
                link = task_link(self.base_url, task.id)
            else:
                run = self.core.get_run(q.run_id)
                task = self.core.get_task(run.task_id)
                link = question_link(self.base_url, q.id)
            # end M4 Task 9
            lines.append(f"• {q.kind} — {agent_title(task)}: {link}")
        return "\n".join(lines)
