"""Telegram channel: questions out with buttons, answers and chat back in."""

import asyncio
import logging
import re  # 086 T5
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta  # P1 Task 10
from pathlib import Path  # mockups Task 5
from typing import Any

import httpx

from switchboard import (
    attention,  # Pair Task 3
    attention_store,  # Pair Task 3
)
from switchboard.attention import Event, push_now  # Pair Task 3
from switchboard.attention_store import Item, Presence  # Pair Task 3
from switchboard.channels import (
    approval_cards,  # chat approvals
    connector_cards,  # Connectors Task 3
    crew_cards,  # 088 T7
    grants_telegram,  # yolo mode
)
from switchboard.channels.render import (
    DashboardOnly,  # M4 Task 9
    HooksDashboardOnly,  # M4R final fix P
    NeedsText,  # M4 Task 9
    Rendered,
    answered_text,
    callback_to_answer,
    mockup_lines,  # mockups Task 5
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
    mockups,  # mockups Task 5
)
from switchboard.core.mockup_render import MAX_PNG, Renderer  # mockups Task 5
from switchboard.core.models import (  # P2b Final
    Message,
    Question,
    agent_title,
    orchestrator_first,  # orchestrator first
)
from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import AlreadyAnswered, NotFound
from switchboard.core.snapshot import format_status, status_snapshot
from switchboard.core.store import iso, new_id  # Pair Task 3; 086 T7: iso
from switchboard.helpers import proposals as helper_proposals  # P2c Task 5
from switchboard.orchestrator.agent import mark_user_message_handled
from switchboard.text import MAX_UNITS, truncate, utf16_len  # mockups Task 5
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
# 086 T7: the heartbeats the notification monitor reads (core/notify_watch.py):
# the last good poll and the start of the current run of failed polls, the
# last good send, the start of the current run of failed sends and its status
# class (never Telegram's text). Written at most once per BEAT_SECONDS while
# nothing changes, so a fast poll costs nothing.
POLL_OK_KEY = "notify.telegram.poll_ok_at"
POLL_ERROR_AT_KEY = "notify.telegram.poll_error_at"  # a run of failed polls began
SEND_OK_KEY = "notify.telegram.send_ok_at"
SEND_ERROR_AT_KEY = "notify.telegram.send_error_at"
SEND_ERROR_KEY = "notify.telegram.send_error"
BEAT_SECONDS = 15


def status_class(exc: BaseException) -> str:
    """A failed send as a class: "network", "rate limited", "HTTP 5xx"..."""
    if isinstance(exc, TelegramError):
        if exc.status == 429:
            return "rate limited"
        return f"HTTP {exc.status // 100}xx" if exc.status >= 100 else "HTTP error"
    return "network"


# end 086 T7
# P1 Task 10
LAST_OPERATOR_KEY = "telegram.last_operator_at"
DIGEST_WINDOW = timedelta(hours=24)
# end P1 Task 10
# yolo mode: both name /grants (channels/grants_telegram.py).
HELP = (
    "Write to me to talk to the orchestrator. Shortcuts: /status, /inbox, "
    "/stop <run_id>, /grants, /watch <PR>, /watches, /new (a new chat session), "
    "/gate (the 034 checklist), /drain [reason], /undrain, /stopall, "
    "/stopall off (crew, when it is on), "
    "/crew pause|stop|resume (your crew loops, 088 T15). "
    "Answer a question with its buttons or by replying to it."
)
NEW_SESSION_TEXT = "New session started. Earlier sessions are in the web chat."  # 051
ORCHESTRATOR_OFF = (
    "The orchestrator is off. Use /status, /inbox, /stop <run_id>, /grants or the "
    "web page."
)
INVALID_BUTTON = "That button is no longer valid."
# 086 T5: the "PR ready" notice's Merge (`mg:<task id>:<head>`, R32)
MERGE_PREFIX = "mg"
NOT_WATCHED = (
    "The PR is not watched yet. Try again in a minute, or merge from the dashboard."
)
MERGE_PRESSED = "✓ Merge pressed: Core merges this head once GitHub allows it."
MERGE_UNDER_WAY = "✓ This merge is already under way."
NO_ALWAYS = "There is no Always allow for this request."
KEYBOARD_FAILED = "Could not change the buttons. Use the web page."
MERGE_DATA = re.compile(r"mg:(t_[0-9a-f]{12}):([0-9a-f]{40})")
# end 086 T5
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

# mockups correction 1 (vd_38303e12f613/p1): room kept in a text that carries
# photos for the longest mockup lines `_send` adds after them, and the least
# room worth keeping for earlier texts joined before the newest.
MOCKUP_RESERVE = utf16_len(
    "\n\n" + "\n".join(mockup_lines(2 * mockups.MAX_FILES, 0, mockups.MAX_FILES))
)
MIN_EARLIER = 200
# end mockups correction 1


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


# mockups Task 5
@dataclass(frozen=True)
class Photo:
    """A design mockup to send before its question's text (rendered to PNG
    in the send path, never when the question is raised)."""

    mockup_id: str
    caption: str


# end mockups Task 5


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
    # Pair Task 3: a silent push (the merged PR); the task it is for and the
    # attention items it carries (marked sent once Telegram has it)
    silent: bool = False
    task_id: str | None = None
    items: tuple[str, ...] = ()
    # end Pair Task 3
    # mockups Task 5: sent first (one photo or an album), then the text
    # with a line saying how many are shown above or on the dashboard
    photos: tuple[Photo, ...] = ()
    # 086 T7: the items whose text was withheld (the exfil notice went)
    withheld: tuple[str, ...] = ()


# Pair Task 3
@dataclass(frozen=True)
class _Parked:
    """A text the gate held for its task (focus or the 30 s burst)."""

    item: Item
    text: str
    buttons: Buttons | None
    message_id: str | None
    reply_to: int | None
    photos: tuple[Photo, ...] = ()  # mockups Task 5: held with their text
    withheld: bool = False  # 086 T7: the exfil notice stands in for the text


# end Pair Task 3


class TelegramChannel:
    gh_runner: Any = None  # Orchestrator push_branch: app.build sets it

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
        presence: Presence | None = None,  # Pair Task 3
        # mockups Task 5: where Core keeps the mockups, the SVG/HTML
        # rasteriser (None: PNGs only) and whether photos are sent at all
        mockups_dir: Path | None = None,
        renderer: Renderer | None = None,
        mockup_photos: bool = True,
        # end mockups Task 5
    ) -> None:
        self.manager = manager
        self.core = manager.core
        self.api = api
        self.chat_id = chat_id
        self.base_url = base_url.rstrip("/")
        self.on_user_text = on_user_text
        # 051 Task 3: /new (app.py: Orchestrator.new_session); None: the
        # data only (the orchestrator is off)
        self.on_new_session: Callable[[], Awaitable[Any]] | None = None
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
        # Pair Task 3: the daemon's Presence (the bound one unless given);
        # texts held per task, their re-check timers, the tasks with a push
        # in the outbox, and the items queued or held (never posted twice).
        self.presence = (
            presence if presence is not None else attention_store.presence_of(self.core)
        )
        self._held: dict[str, list[_Parked]] = {}
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._inflight: dict[str, int] = {}
        self._pending: set[str] = set()
        # end Pair Task 3
        # Connectors Task 3: the orchestrator's connector write approvals
        # (app.build sets it; None: no `c:` button is valid).
        self.connector_approvals: Any = None
        # mockups Task 5
        self.mockups_dir = mockups_dir
        self.renderer = renderer
        self.mockup_photos = mockup_photos
        # end mockups Task 5
        # 086 T7: the heartbeats' last writes (BEAT_SECONDS apart at most)
        self._poll_beat: datetime | None = None
        self._poll_failing = False
        self._send_beat: datetime | None = None
        self._send_failing: str | None = None  # the class of the failing run
        # end 086 T7

    # 086 T5: telegram.merge_button / always_behind_more, read at use time
    def _flags(self) -> Any:
        from switchboard.config import TelegramSettings

        settings = getattr(getattr(self.manager, "config", None), "settings", None)
        return getattr(settings, "telegram", None) or TelegramSettings()

    # end 086 T5

    # --- outgoing ------------------------------------------------------

    # Pair Task 3: every send passes the attention gate. `post` takes the
    # item the gate made for this text: Unread and Drop never reach
    # Telegram (the web shows them), Interrupt(push="none") is never queued,
    # "hold" parks the text for its task until the burst ends or the
    # operator leaves the task, and "now" queues it.
    def post(
        self,
        text: str,
        *,
        item: Item,
        buttons: Buttons | None = None,
        message_id: str | None = None,
        reply_to: int | None = None,
        photos: tuple[Photo, ...] = (),  # mockups Task 5
    ) -> None:
        if item.decision != "interrupt":
            return
        if item.sent_at is not None or item.id in self._pending:
            return
        push = item.push if item.push is not None else self._push(item)
        if push == "none":
            return
        sent, buttons = outgoing(text, buttons, self.base_url)  # M4S final fix A
        # mockups Task 5: a withheld text takes its photos with it
        photos = photos if sent == text else ()
        parked = _Parked(
            item, sent, buttons, message_id, reply_to, photos,
            withheld=sent != text,  # 086 T7
        )  # fmt: skip
        task = item.task_id
        if task is not None and (
            push == "hold" or task in self._held or self._inflight.get(task)
        ):
            self._park(parked)
            if push == "now":
                self._recheck(task)  # joins what waits, sent together when due
            return
        self._enqueue(self._outgoing([parked]))

    def _enqueue(self, out: Outgoing) -> None:
        """The only writer of the outbox."""
        if out.message_id is not None:
            self._queued.add(out.message_id)
        if out.task_id is not None and out.items:
            self._inflight[out.task_id] = self._inflight.get(out.task_id, 0) + 1
        self._pending.update(out.items)
        self._outbox.put_nowait(out)

    def _push(self, item: Item) -> str:
        """The push for an item decided earlier (read back by message or
        key): seeded ones are never pushed; others are re-decided from the
        task's facts now, on purpose. Inside one daemon the facts are the
        ones record_tx used; after a restart the decision must be made
        again (the focus and the outbox it was held for are gone)."""
        if item.seeded:
            return "none"
        now = self.core.clock()
        facts = attention_store.task_facts(self.core, item.task_id, now, self.presence)
        return push_now(facts, now)

    def _outgoing(self, parked: list[_Parked]) -> Outgoing:
        """One message for these texts: joined by a blank line, with the
        newest one's buttons, reply and messages row."""
        newest = parked[-1]
        # mockups correction 1 (vd_38303e12f613/p1): the text and its photos
        # are cut together (`_joined`)
        text, photos = self._joined(parked)
        return Outgoing(
            text,
            newest.buttons,
            newest.message_id,
            newest.reply_to,
            silent=all(p.item.silent for p in parked),
            task_id=newest.item.task_id,
            items=tuple(p.item.id for p in parked),
            photos=photos,
            withheld=tuple(p.item.id for p in parked if p.withheld),  # 086 T7
        )

    # mockups correction 1 (vd_38303e12f613/p1)
    def _joined(self, parked: list[_Parked]) -> tuple[str, tuple[Photo, ...]]:
        """The message text for these texts and the photos it may carry.

        Texts without photos are joined and cut as before. Texts with
        photos leave room for the mockup lines `_send` adds (MOCKUP_RESERVE),
        so the text is never cut again after its photos went. When joined
        texts do not fit and the newest has photos, the newest is kept whole
        (it owns the buttons, the reply and the messages row) and the
        earlier ones are cut; otherwise the joined text is cut from its end,
        as before. Only the photos of a text carried whole are sent, so no
        photo goes without the text that says what it is."""
        link = f"{self.base_url}/"
        texts = [p.text for p in parked]
        if not any(p.photos for p in parked):  # as before mockups
            if len(parked) == 1:
                return texts[0], ()
            return truncate("\n\n".join(texts), link), ()
        budget = MAX_UNITS - MOCKUP_RESERVE
        joined = "\n\n".join(texts)
        if utf16_len(joined) <= budget:
            return joined, self._photos_of(parked)
        if len(parked) == 1:  # its own head and link stay: its photos too
            return truncate(joined, link, budget), self._photos_of(parked)
        room = budget - utf16_len(texts[-1]) - 2
        if parked[-1].photos and room >= MIN_EARLIER:
            head = truncate("\n\n".join(texts[:-1]), link, room)
            kept = [*self._carried(parked[:-1], head, link), parked[-1]]
            return head + "\n\n" + texts[-1], self._photos_of(kept)
        text = truncate(joined, link, budget)
        return text, self._photos_of(self._carried(parked, text, link))

    @staticmethod
    def _carried(parked: list[_Parked], text: str, link: str) -> list[_Parked]:
        """The texts `text` (their join, maybe cut by `truncate`) holds whole."""
        cut = f"\n… (truncated) {link}".rstrip()
        end = len(text) - len(cut) if text.endswith(cut) else len(text)
        kept, at = [], 0
        for p in parked:
            if at + len(p.text) <= end:
                kept.append(p)
            at += len(p.text) + 2
        return kept

    @staticmethod
    def _photos_of(parked: list[_Parked]) -> tuple[Photo, ...]:
        return tuple(ph for p in parked for ph in p.photos)[: mockups.MAX_FILES]

    # end mockups correction 1

    def _park(self, parked: _Parked) -> None:
        task = parked.item.task_id
        assert task is not None
        self._held.setdefault(task, []).append(parked)
        self._pending.add(parked.item.id)
        self._arm(task)

    def _due(self, task_id: str) -> bool:
        if self._inflight.get(task_id):
            return False
        now = self.core.clock()
        facts = attention_store.task_facts(self.core, task_id, now, self.presence)
        return push_now(facts, now) == "now"

    def _arm(self, task_id: str) -> None:
        """Re-check the task when its burst ends (BURST_SECONDS after its
        last push; a focus hold re-checks every BURST_SECONDS, and the
        stream's blur releases it at once). The daemon's tick re-checks too."""
        if task_id in self._timers:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop (a sync caller): the tick re-checks
        burst = attention.BURST_SECONDS
        delay = float(burst)
        facts = attention_store.task_facts(
            self.core, task_id, self.core.clock(), self.presence
        )
        if facts is not None and facts.last_push_at is not None:
            elapsed = (self.core.clock() - facts.last_push_at).total_seconds()
            delay = burst - elapsed
        self._timers[task_id] = loop.call_later(max(delay, 1.0), self._fire, task_id)

    def _fire(self, task_id: str) -> None:
        self._timers.pop(task_id, None)
        try:
            self._recheck(task_id)
        except Exception:
            log.exception("re-checking the held Telegram texts of %s failed", task_id)

    def _recheck(self, task_id: str) -> None:
        if task_id not in self._held:
            return
        if self._due(task_id):
            self._release(task_id)
        else:
            self._arm(task_id)

    def _wanted(self, parked: _Parked) -> bool:
        """Still worth sending: never sent, open (or replaced by a newer
        item of its task), and its question, if any, still pending."""
        now = attention_store.get_item(self.core, parked.item.id)
        if now is None or now.sent_at is not None:
            return False
        if now.closed_at is not None and not attention_store.replaced(
            self.core, now.id
        ):
            return False
        if parked.message_id is not None:
            row = self.core.get_message(parked.message_id)
            if row.question_id is not None:
                try:
                    q = self.core.get_question(row.question_id)
                except NotFound:
                    return False
                return q.status == "pending"
        return True

    def _release(self, task_id: str) -> None:
        """Send what the task holds as one message (nothing when no text
        is still wanted)."""
        parked = self._held.pop(task_id, [])
        timer = self._timers.pop(task_id, None)
        if timer is not None:
            timer.cancel()
        for p in parked:
            self._pending.discard(p.item.id)
        live = [p for p in parked if self._wanted(p)]
        if live:
            self._enqueue(self._outgoing(live))

    def flush_held(self, task_id: str) -> None:
        """The operator left the task (app.py, on Presence blur): what it
        holds is sent unless the burst still holds it."""
        self._recheck(task_id)

    def recheck_held(self) -> None:
        """The daemon's tick: every task whose hold has ended is sent."""
        for task_id in list(self._held):
            self._recheck(task_id)

    def cancel_timers(self) -> None:
        """Shutdown: no re-check may run on a stopped loop."""
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()

    def _gated(
        self,
        text: str,
        event: Callable[[str], Event],
        *,
        question_id: str | None = None,
        kind: str | None = None,
    ) -> tuple[str, Item]:
        """Record an operator row and its attention item in one transaction."""
        with self.core.tx():
            message_id = self.core._record_message_tx(
                "core_to_user", "telegram", text, question_id=question_id, kind=kind
            )
            item = attention_store.record_tx(
                self.core,
                event(message_id),
                message_id=message_id,
                presence=self.presence,
            )
        return message_id, item

    def _reply(
        self, text: str, *, buttons: Buttons | None = None, reply_to: int | None = None
    ) -> None:
        """An answer to the operator's own message or tap (R16: always sent)."""
        item = attention_store.gate(
            self.core,
            Event("chat.reply", f"reply:{new_id('rp')}", None, self.core.clock()),
            presence=self.presence,
        )
        self.post(
            truncate(text, f"{self.base_url}/"),
            item=item,
            buttons=buttons,
            reply_to=reply_to,
        )

    async def send_to_user(
        self,
        text: str,
        kind: str | None = None,
        *,
        wake: str | None = None,
        event: str | None = None,  # Pair Task 4: a notice's own kind
        # 075c: a question's deadline notice names its question (a reply to
        # it answers the question) and its task (a quiet item needs one)
        question_id: str | None = None,
        task_id: str | None = None,
    ) -> None:
        """A message from the orchestrator to me: recorded with its item,
        then posted. A reply to the operator's own message (`wake ==
        "user_message"`) is `chat.reply` and sends; text from any other wake
        is `chat.relay` (Unread: the web chat only, R16). A Core notice
        (`kind == "notice"`: account health, the orchestrator's warnings)
        is `core.notice` and sends. Pair Task 4: a notice with its own
        `event` kind (the cache-TTL advice: `advice.change`) is that kind."""
        now = self.core.clock()
        with self.core.tx():
            mid = self.core._record_message_tx(
                "orch_to_user", "telegram", text, kind=kind,
                question_id=question_id,  # 075c
            )  # fmt: skip
            if event is not None:  # Pair Task 4
                gated = Event(event, f"msg:{mid}", task_id, now)  # 075c: task_id
            elif kind == "notice":
                gated = Event("core.notice", f"msg:{mid}", None, now)
            elif wake == "user_message":
                gated = Event("chat.reply", f"msg:{mid}", None, now)
            else:
                gated = Event("chat.relay", f"msg:{mid}", None, now)
            item = attention_store.record_tx(
                self.core, gated, message_id=mid, presence=self.presence
            )
        self.post(truncate(text, f"{self.base_url}/"), item=item, message_id=mid)

    # end Pair Task 3

    # Connectors Task 3
    def post_connector_card(self, approval: Any, lines: list[str]) -> None:
        """An orchestrator connector write waiting for Allow / Deny
        (ConnectorApprovals.on_raised). Never raises into the caller."""
        try:
            timeout = getattr(self.connector_approvals, "timeout", 0) or 0
            text, buttons = connector_cards.card_message(approval, lines, timeout)
            mid, item = self._gated(
                text,
                lambda m: Event(
                    "gate.connector", f"connector:{approval.id}", None, self._now()
                ),
            )
            self.post(text, item=item, buttons=buttons, message_id=mid)
        except Exception:
            log.exception("could not post connector approval %s", approval.id)

    # end Connectors Task 3

    async def listener(self, kind: str, data: dict[str, Any]) -> None:
        """RunManager listener. Never raises: it runs inside RunManager.question."""
        # P1 Task 6: a runtime's accounts are all at their limit (one notice
        # per episode; the text is Core's own).
        if kind == "capacity_out":
            try:
                text = str(data["text"])
                # Pair Task 3: waiting for capacity is Unread (the web only)
                mid, item = self._gated(
                    text,
                    lambda m: Event("capacity.waiting", f"msg:{m}", None, self._now()),
                )
                self.post(text, item=item, message_id=mid)
                # end Pair Task 3
            except Exception:
                log.exception("could not post the provider-out notice %s", data)
            return
        # end P1 Task 6
        # yolo mode: a grant proposal, with its Grant / 1 hour / No buttons.
        if kind == "grant_proposed":
            try:
                g = grants.get(self.core, data["grant_id"])
                text, buttons = grants_telegram.proposal_message(g)
                # Pair Task 3
                mid, item = self._gated(
                    text,
                    lambda m: Event("gate.grant", f"grant:{g.id}", None, self._now()),
                )
                self.post(text, item=item, buttons=buttons, message_id=mid)
                # end Pair Task 3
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
            # Pair Task 3: through the one writer
            self._enqueue(Outgoing("", collapse_of=str(data["question_id"])))
            return
        if kind == "approval_always":
            try:
                text = str(data.get("text", ""))
                # Pair Task 3
                mid, item = self._gated(
                    text, lambda m: Event("chat.reply", f"msg:{m}", None, self._now())
                )
                self.post(text, item=item, message_id=mid)
                # end Pair Task 3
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
        rendered = approval_cards.render_batch(
            members, bid, self.base_url,
            always_behind_more=self._flags().always_behind_more,  # 086 T5
        )  # fmt: skip
        # Pair Task 3: the batch message carries its newest question's item
        mid, item = self._gated(
            rendered.text,
            lambda _m: attention_store.event_for_question(self.core, q),
            question_id=q.id,
        )
        self._batches[bid] = (ids, mid)
        self._batch_rows.add(mid)
        self.post(rendered.text, item=item, buttons=rendered.buttons, message_id=mid)
        # end Pair Task 3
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
        self._enqueue(Outgoing(text, edit_of=telegram_message_id))  # Pair Task 3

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
                # Pair Task 3: the operator asked for them: a reply
                self._queue_question(self.core.get_question(i), None, reply=True)
            return f"Posted {len(pending)} requests one by one below."
        if self._flags().always_behind_more:  # 086 T5: never one tap
            return INVALID_BUTTON
        return await self._always(pending[0])

    # 086 T5 (R35)
    async def _more(
        self, q: Question, token: str, message: dict[str, Any] | None
    ) -> str:
        """More (`m`): the tapped card's keyboard becomes the offer and Back;
        Back (`b`): it goes back to Deny / Allow once / More. Only with
        telegram.always_behind_more on, only while the question is pending,
        and only on the card's own message. The note for the tap."""
        if not self._flags().always_behind_more:
            return INVALID_BUTTON
        if q.status != "pending":
            return already_answered_text(q)
        tapped = (message or {}).get("message_id")
        row = (
            self.core.message_by_external_id("telegram", str(tapped))
            if isinstance(tapped, int)
            else None
        )
        if row is None or row.question_id != q.id or row.id in self._batch_rows:
            return INVALID_BUTTON
        assert isinstance(tapped, int)
        card = approvals.card(self.manager, q)
        if token == "m":
            buttons = approval_cards.more_keyboard(card)
        else:
            buttons = approval_cards.card_keyboard(card)
        if buttons is None:
            return NO_ALWAYS
        # the labels are Core's words, scanned as every message is
        labels = "\n".join(b["text"] for line in buttons for b in line)
        if outgoing(labels, None, self.base_url)[0] != labels:
            return INVALID_BUTTON
        try:
            await self.api.edit_message_reply_markup(self.chat_id, tapped, buttons)
        except TelegramError as exc:
            # a double tap: the keyboard is already this one (Telegram's 400)
            if "message is not modified" not in exc.description:
                log.warning("could not swap the buttons of message %s: %r", tapped, exc)
                return KEYBOARD_FAILED
        except httpx.TransportError as exc:
            log.warning("could not swap the buttons of message %s: %r", tapped, exc)
            return KEYBOARD_FAILED
        return ""

    def _merge_button(self, data: str) -> str:
        """The "PR ready" notice's Merge (R32, R33): with
        telegram.merge_button on, the task's watch (resolved now: the notice
        is posted before the watch exists) is pressed at the notice's head
        through the merge lane, which refuses a moved head and makes a second
        press the same request. Every refusal is the lane's own text."""
        from switchboard.prwatch import actions, merge_lane, store

        if not self._flags().merge_button:
            return INVALID_BUTTON
        m = MERGE_DATA.fullmatch(data)
        if m is None:
            return INVALID_BUTTON
        task_id, head = m.group(1), m.group(2)
        w = store.watch_for_task(self.core.conn, task_id)
        if w is None:
            return NOT_WATCHED
        settings = self.manager.config.settings.pr_watch
        try:
            _, new = merge_lane.press(
                self.core, settings, w.id, head, by="operator", via="telegram"
            )
        except actions.ActionError as exc:
            return str(exc)
        return MERGE_PRESSED if new else MERGE_UNDER_WAY

    # end 086 T5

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
        if orchestrator_first(q) and self.core.question_message(q.id, "telegram"):
            return
        # end M4 Task 13a
        self._queue_question(q, None)

    # M4 Task 9
    def notice(self, text: str) -> None:
        """A Core notice to the operator (M4: only "PR opened", D15): recorded
        with its item first, so a restart re-sends it while unsent (R8)."""
        # Pair Task 3
        mid, item = self._gated(
            text, lambda m: Event("core.notice", f"msg:{m}", None, self._now())
        )
        self.post(truncate(text, f"{self.base_url}/"), item=item, message_id=mid)
        # end Pair Task 3

    def post_recorded(self, message_id: str) -> None:
        """Queue a core_to_user row Core wrote in its own transaction (plan
        review I10: the "PR opened" row deliver_tx writes). A row already
        queued or already stamped is not queued again."""
        if message_id in self._queued:
            return
        row = self.core.get_message(message_id)
        if row.external_id is not None:
            return
        # Pair Task 3: the item its producer recorded; none (a producer the
        # gate does not know yet) is gated here as a Core notice (R9: an
        # interrupt, logged).
        item = attention_store.item_for_message(self.core, message_id)
        if item is None:
            log.warning(
                "message %s reached Telegram without an attention item;"
                " gated as a Core notice",
                message_id,
            )
            item = attention_store.gate(
                self.core,
                Event("core.notice", f"msg:{message_id}", None, self._now()),
                message_id=message_id,
                presence=self.presence,
            )
        self.post(
            truncate(row.text, f"{self.base_url}/"), item=item, message_id=row.id
        )
        # end Pair Task 3

    # end M4 Task 9

    def resend_undelivered(self) -> None:
        """Channel start step (Pair Task 3, R8): the outbox is in memory, so
        a restart loses what was queued or held. Each interrupt decided live
        and never sent is sent once; restored state is never news: a pending
        question no gate has seen is recorded seeded (shown, never pushed)."""
        # M4 Task 9: run and workflow questions (plan review I10); a routine
        # question nobody escalated is not the operator's (D15).
        for q in self.core.all_pending_questions():
            if not operator_facing(q):
                continue
            # end M4 Task 9
            event = attention_store.event_for_question(self.core, q, seeded=True)
            if attention_store.item_for_key(self.core, event.key) is None:
                attention_store.gate(self.core, event, presence=self.presence)
        for item in attention_store.unsent_interrupts(self.core):
            assert item.message_id is not None
            if item.message_id in self._queued:
                continue
            row = self.core.get_message(item.message_id)
            if row.question_id is None:
                self.post(
                    truncate(row.text, f"{self.base_url}/"),
                    item=item,
                    message_id=row.id,
                )
                continue
            try:
                q = self.core.get_question(row.question_id)
            except NotFound:
                continue
            if q.status == "pending" and operator_facing(q):
                self._queue_question(q, row, item=item)

    def _queue_question(
        self,
        q: Question,
        row: Message | None,
        *,
        item: Item | None = None,
        reply: bool = False,
    ) -> None:
        try:
            # M4 Task 9: a workflow question has no run.
            if q.run_id is None:
                task = wq.task_of(self.core, q)
                rendered = render_workflow_question(q, task, self.base_url)
            # chat approvals: a permission question is an approval card
            elif approvals.is_card(q):
                card = approvals.card(self.manager, q)
                rendered = approval_cards.render_card(
                    card, self.base_url,
                    always_behind_more=self._flags().always_behind_more,  # 086 T5
                )  # fmt: skip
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
        # Pair Task 3: the question's item (one per question, F19); a repost
        # the operator asked for is a reply of its own.
        message_id = row.id if row is not None else None
        if item is None:
            if reply:
                message_id, item = self._gated(
                    rendered.text,
                    lambda m: Event("chat.reply", f"msg:{m}", None, self._now()),
                    question_id=q.id,
                )
            else:
                event = attention_store.event_for_question(self.core, q)
                item = attention_store.item_for_key(self.core, event.key)
                if item is None:
                    message_id, item = self._gated(
                        rendered.text, lambda _m: event, question_id=q.id
                    )
                elif message_id is None:
                    message_id = item.message_id
        self.post(
            rendered.text,
            item=item,
            buttons=rendered.buttons,
            message_id=message_id,
            photos=self._photos_for(q),  # mockups Task 5
        )
        # end Pair Task 3

    # mockups Task 5
    def _photos_for(self, q: Question) -> tuple[Photo, ...]:
        """The question's mockups that have bytes, with their captions (a
        run question's own, a plan gate's plan's). Never raises."""
        if self.mockups_dir is None:
            return ()
        try:
            found = mockups.for_question(self.core, q)
        except Exception:
            log.exception("could not read the mockups of question %s", q.id)
            return ()
        return tuple(
            Photo(m.id, mockups.caption(q, m)) for m in found if m.problem is None
        )[: mockups.MAX_FILES]

    async def _photo_png(self, photo: Photo) -> bytes | str | None:
        """The PNG to send, None (not sendable: missing, no render, too
        large) or "withheld" (the caption or SVG/HTML source was flagged)."""
        assert self.mockups_dir is not None
        if exfil_scan.scan_published([(TELEGRAM_LABEL, photo.caption)]).findings:
            return "withheld"
        m = self.core.get_mockup(photo.mockup_id)
        try:
            data = await asyncio.to_thread(mockups.read_verified, self.mockups_dir, m)
        except mockups.Unverified as exc:
            log.warning("mockup %s is not sent: %s", m.id, exc)
            return None
        if m.kind == "png":
            png: bytes | None = data
        else:
            source = data.decode("utf-8", "replace")
            if exfil_scan.scan_published([(TELEGRAM_LABEL, source)]).findings:
                return "withheld"
            if self.renderer is None:
                return None
            png = await self.renderer.render(str(m.kind), data)
        if png is None or len(png) > MAX_PNG or not png.startswith(mockups.PNG_MAGIC):
            return None
        return png

    async def _send_photos(self, item: Outgoing) -> list[str]:
        """Send the item's mockups first: one sendPhoto, or an album of 2 to
        8. A failure is logged and never blocks the text; the lines the
        text gets say what was sent."""
        if not self.mockup_photos or self.mockups_dir is None:
            return mockup_lines(len(item.photos), 0, 0)
        ready: list[tuple[bytes, str]] = []
        withheld = 0
        for photo in item.photos:
            try:
                got = await self._photo_png(photo)
            except Exception:
                log.exception("could not prepare mockup %s", photo.mockup_id)
                got = None
            if got == "withheld":
                withheld += 1
            elif isinstance(got, bytes):
                ready.append((got, photo.caption))
        sent = 0
        if ready:
            wait = self._last_sent + self.min_interval - self._monotonic()
            if wait > 0:
                await self._sleep(wait)
            try:
                if len(ready) == 1:
                    png, caption = ready[0]
                    await self.api.send_photo(
                        self.chat_id, png, caption, disable_notification=item.silent
                    )
                else:
                    await self.api.send_media_group(
                        self.chat_id, ready, disable_notification=item.silent
                    )
                sent = len(ready)
            except Exception as exc:
                n = len(ready)
                log.warning("could not send %d mockups to Telegram: %r", n, exc)
            finally:
                self._last_sent = self._monotonic()
        return mockup_lines(len(item.photos), sent, withheld)

    def _with_lines(self, text: str, lines: list[str]) -> str:
        if not lines:
            return text
        extra = "\n\n" + "\n".join(lines)
        if utf16_len(text + extra) > MAX_UNITS:
            text = truncate(text, f"{self.base_url}/", MAX_UNITS - utf16_len(extra))
        return text + extra

    # end mockups Task 5

    async def send_one(self, item: Outgoing) -> None:
        try:
            await self._send(item)
        finally:
            if item.message_id is not None:
                self._queued.discard(item.message_id)
            # Pair Task 3
            self._pending.difference_update(item.items)
            if item.task_id is not None and item.items:
                left = self._inflight.get(item.task_id, 1) - 1
                if left > 0:
                    self._inflight[item.task_id] = left
                else:
                    self._inflight.pop(item.task_id, None)
            # end Pair Task 3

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
        # mockups Task 5: the photos go first, once (a retried text does not
        # send them again)
        text = item.text
        if item.photos:
            text = self._with_lines(text, await self._send_photos(item))
        # end mockups Task 5
        while True:
            wait = self._last_sent + self.min_interval - self._monotonic()
            if wait > 0:
                await self._sleep(wait)
            try:
                result = await self.api.send_message(
                    self.chat_id,
                    text,
                    buttons=buttons,
                    reply_to=item.reply_to,
                    disable_notification=item.silent,  # Pair Task 3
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
                    # Pair Task 3: given up on, so a restart does not try
                    # it again (it would be rejected on every start)
                    # 086 T7: rejected; Telegram answered, so a run of
                    # failed sends before it is over (the rejected check
                    # counts this one)
                    self._mark_sent(item, "rejected")
                    if self._send_failing is not None:
                        self._beat_send_ok()
                    # end 086 T7
                    return
                log.warning("Telegram send failed, retrying: %s", exc)
                self._beat_send_failed(exc)  # 086 T7
                pause = retry_delay(exc.retry_after) if exc.status == 429 else delay
                await self._sleep(max(pause, delay))
            except httpx.TransportError as exc:
                log.warning("Telegram unreachable, retrying in %.0fs: %r", delay, exc)
                self._beat_send_failed(exc)  # 086 T7
                await self._sleep(delay)
            else:
                self._last_sent = self._monotonic()
                self._beat_send_ok()  # 086 T7
                self._stamp(item, result)
                self._mark_sent(item)  # Pair Task 3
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

    # Pair Task 3
    def _mark_sent(self, item: Outgoing, outcome: str = "sent") -> None:
        """The items this message carried are sent (the burst counts from
        here; a restart does not send them again). 086 T7: with what became
        of each (`outcome`; an item whose text was withheld: `withheld`)."""
        now = self.core.clock()
        for item_id in item.items:
            # 086 T7
            withheld = outcome == "sent" and item_id in item.withheld
            each = "withheld" if withheld else outcome
            # end 086 T7
            try:
                attention_store.mark_sent(self.core, item_id, now, each)
            except Exception:
                log.exception("could not mark attention item %s sent", item_id)

    # end Pair Task 3

    # 086 T7: the heartbeats (kv). A write fails quietly: the monitor then
    # reads an old beat, which is what it is there to notice.
    def _due_beat(self, last: datetime | None, now: datetime) -> bool:
        return last is None or (now - last).total_seconds() >= BEAT_SECONDS

    def _clear_beats(self, *keys: str) -> None:
        try:
            with self.core.tx():
                for key in keys:
                    self.core.set_kv_tx(key, None)
        except Exception:
            log.exception("could not clear the Telegram failure stamps")

    def _beat_poll_ok(self) -> None:
        now = self.core.clock()
        if not self._poll_failing and not self._due_beat(self._poll_beat, now):
            return
        try:
            self.core.set_kv(POLL_OK_KEY, iso(now))
            self._poll_beat, self._poll_failing = now, False
        except Exception:
            log.exception("could not record the Telegram poll heartbeat")

    def _beat_poll_failed(self) -> None:
        """The first failed poll of a run stamps when it began (one write)."""
        if self._poll_failing:
            return
        try:
            self.core.set_kv(POLL_ERROR_AT_KEY, iso(self.core.clock()))
            self._poll_failing = True
        except Exception:
            log.exception("could not record the Telegram poll failure")

    def _beat_send_ok(self) -> None:
        now = self.core.clock()
        if self._send_failing is None and not self._due_beat(self._send_beat, now):
            return
        try:
            self.core.set_kv(SEND_OK_KEY, iso(now))
            self._send_beat, self._send_failing = now, None
        except Exception:
            log.exception("could not record the Telegram send heartbeat")

    def _beat_send_failed(self, exc: BaseException) -> None:
        """The first failure of a run stamps when it began; a later one
        writes only when the class changes."""
        cls = status_class(exc)
        if self._send_failing == cls:
            return
        try:
            with self.core.tx():
                if self._send_failing is None:
                    self.core.set_kv_tx(SEND_ERROR_AT_KEY, iso(self.core.clock()))
                self.core.set_kv_tx(SEND_ERROR_KEY, cls)
            self._send_failing = cls
        except Exception:
            log.exception("could not record the Telegram send failure")

    # end 086 T7

    async def send_loop(self) -> None:
        # 086 T7: a run of failed sends is in memory; one a stopped daemon
        # left in kv is over (a stale stamp would keep `sending` failing)
        self._clear_beats(SEND_ERROR_AT_KEY, SEND_ERROR_KEY)
        while True:
            item = await self._outbox.get()
            try:
                await self.send_one(item)
            except Exception:
                log.exception("Telegram send failed; message dropped")
                self._mark_sent(item, "dropped")  # 086 T7: re-sent at a restart

    async def flush(self) -> None:
        """Send everything queued right now, in order (tests)."""
        while not self._outbox.empty():
            await self.send_one(self._outbox.get_nowait())

    # --- incoming ------------------------------------------------------

    async def poll_once(self) -> int:
        stored = self.core.get_kv(OFFSET_KEY)
        updates = await self.api.get_updates(int(stored) if stored else None)
        self._beat_poll_ok()  # 086 T7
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
        self._clear_beats(POLL_ERROR_AT_KEY)  # 086 T7: as send_loop
        while True:
            try:
                await self.poll_once()
            except Exception as exc:
                log.warning("Telegram poll failed, retrying in %.0fs: %r", delay, exc)
                self._beat_poll_failed()  # 086 T7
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
        # Orchestrator push_branch: the agent/CI push question (`pc:`)
        from switchboard.orchestrator import push_ci

        if push_ci.is_button(data):
            from switchboard.core.github import run_cmd

            return await push_ci.handle_button(
                self.core, self.manager.config, data, self.gh_runner or run_cmd
            )
        # end Orchestrator push_branch
        # 088 T7: a platform crew card's buttons (`cw:`)
        if crew_cards.is_button(data):
            return await self._crew_button(data, callback)
        # end 088 T7
        # P2 Task 4: PR watch buttons (`pw:`)
        if data.startswith("pw:"):
            return await self._watch_button(data)
        # end P2 Task 4
        # 086 T5: the "PR ready" notice's Merge (`mg:`)
        if data.startswith(f"{MERGE_PREFIX}:"):
            return self._merge_button(data)
        # end 086 T5
        if grants_telegram.is_grant_button(data):
            return await grants_telegram.handle_button(self.manager, data)
        # end yolo mode
        # Connectors Task 3: a connector write's Allow / Deny (`c:`)
        if connector_cards.is_connector_button(data):
            return await connector_cards.handle_button(self.connector_approvals, data)
        # end Connectors Task 3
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
        # 086 T5: a card's More / Back (`a:<id>:m|b`) swap its keyboard
        if token in ("m", "b"):
            if not approvals.is_card(q):
                return INVALID_BUTTON
            return await self._more(q, token, callback.get("message"))
        # end 086 T5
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
        except NeedsText as exc:
            # 031 Task 3: a composed task's Comment says what to reply.
            if q.body.get("compose"):
                hint = str(exc)
                return f"{hint[:1].upper()}{hint[1:]}."
            # end 031 Task 3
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

    # 088 T7
    async def _crew_button(self, data: str, callback: dict[str, Any]) -> str:
        note = await crew_cards.handle_button(self.manager, data)
        if note == crew_cards.ANSWER_PROMPT:
            card_id = (callback.get("message") or {}).get("message_id")
            self._reply(note, reply_to=card_id)
        return note

    def _crew_reply(self, reply: dict[str, Any], text: str) -> bool:
        """A reply to a crew card is the answer to its ask."""
        row = self.core.message_by_external_id(
            "telegram", str(reply.get("message_id"))
        )
        ask_id = self.core.get_kv(f"crew.card.{row.id}") if row is not None else None
        if ask_id is None:
            return False
        self._reply(
            crew_cards.answer_with_text(self.manager, ask_id, text),
            reply_to=reply.get("message_id"),
        )
        return True

    # end 088 T7
    async def _on_message(self, message: dict[str, Any]) -> None:
        text = str(message.get("text") or "").strip()
        if not text:
            return
        # P1 Task 10: the digest goes out before the reply to this message.
        name = text.split(" ", 1)[0].split("@", 1)[0].lower()
        self._digest_if_back(name if text.startswith("/") else None)
        # end P1 Task 10
        reply = message.get("reply_to_message")
        # 088 T7
        if reply is not None and self._crew_reply(reply, text):
            return
        # end 088 T7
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
            self._reply(ORCHESTRATOR_OFF)  # Pair Task 3
            return
        # No await between recording and this call: the orchestrator's queue
        # stays in rowid order across producers (see Orchestrator).
        await self.on_user_text(text, row.id)

    async def _on_reply(
        self, q: Question, text: str, question_message: dict[str, Any], reply_id: int
    ) -> None:
        # Pair Task 3: each line here answers the operator's reply
        # 075c: a reply to a question Core auto-answered corrects it
        from switchboard.workflow import deadlines

        if q.status != "pending" and not deadlines.auto_answered(q):
            self._reply(already_answered_text(q), reply_to=reply_id)
            return
        try:
            answer = text_reply_to_answer(q, text)
        except ValueError:
            self._reply(self._web_hint(q), reply_to=reply_id)
            return
        if answer is None:
            link = question_link(self.base_url, q.id)
            self._reply(
                f"Use the buttons or the web page to answer this one: {link}",
                reply_to=reply_id,
            )
            return
        # fullaccess multipick: the ✓ line shows the labels picked
        shown = text
        if q.kind == "decision" and len(answer.get("answers") or {}) == 1:
            shown = str(next(iter(answer["answers"].values())))
        note = await self._answer(q, answer, shown, question_message)
        # end fullaccess multipick
        if not note.startswith("✓"):
            self._reply(note, reply_to=reply_id)
        # end Pair Task 3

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
            self._reply(text, buttons=buttons or None)  # Pair Task 3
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
        # 051 Task 3: a new chat session (spec §5)
        elif name == "/new":
            if self.on_new_session is not None:
                await self.on_new_session()
            else:
                from switchboard.core import chat_sessions

                chat_sessions.new(self.core)
            reply = NEW_SESSION_TEXT
        # end 051 Task 3
        # 034 Task 4: the gate checklist; `/gate <id> pass|fail [link] [note]`
        elif name == "/gate":
            reply = self._gate(arg)
        # end 034 Task 4
        # 052 Task 4: crew's drain and stop-all, as the operator via Telegram
        elif name in ("/drain", "/undrain", "/stopall"):
            reply = await self._crew(name, arg)
        # end 052 Task 4
        # 088 T15: the hosted crew loops' controls, as the operator
        elif name == "/crew":
            reply = await self._crew_host(arg)
        # end 088 T15
        else:
            reply = HELP
        self._reply(reply)  # Pair Task 3

    # 052 Task 4
    async def _crew(self, name: str, arg: str) -> str:
        """`/drain [reason]`, `/undrain`, `/stopall` (interrupts every running
        run) and `/stopall off`: crew's line, or why not."""
        from switchboard.core.crew_link import CrewControlError

        link = self.manager.crew
        if link is None:
            return "crew is off (crew.enabled: false)."
        if name == "/drain":
            action, reason = "drain", arg or None
        elif name == "/undrain":
            action, reason = "undrain", None
        elif arg.lower() == "off":
            action, reason = "stop_all_off", None
        elif arg:
            return "Use /stopall (interrupts every run) or /stopall off."
        else:
            action, reason = "stop_all", None
        try:
            text = await link.control(
                action, by="operator", via="telegram", reason=reason,
                manager=self.manager,
            )  # fmt: skip
        except CrewControlError as exc:
            return f"Not done: {exc}."
        return text

    # end 052 Task 4

    # 088 T15
    async def _crew_host(self, arg: str) -> str:
        """`/crew pause|stop|resume`: Switchboard's crew tick, as the operator
        via Telegram."""
        from switchboard.core import crew_host

        if not self.manager.config.settings.crew_platform.enabled:
            return "crew_platform is off (crew_platform.enabled: false)."
        word = arg.lower()
        by, via = "operator", "telegram"
        if word == "pause":
            crew_host.pause(self.core, by=by, via=via)
            return "Crew loops paused: the tick launches and stops nothing."
        if word == "stop":
            names = await crew_host.stop_now(self.core, self.manager, by=by, via=via)
            return (
                f"Crew loops stopped ({len(names)} stopped, code off). "
                "/crew resume runs the tick again."
            )
        if word == "resume":
            crew_host.resume(self.core, by=by, via=via)
            # 088 T17: crew holds a person's own `off`; Start lifts it
            return (
                "Crew tick on. Loops you stopped stay off until you start them "
                "on the Crew desk."
            )
        return (
            "Use /crew pause, /crew stop or /crew resume "
            f"(now {crew_host.state(self.core)})."
        )

    # end 088 T15

    # 034 Task 4
    def _gate(self, arg: str) -> str:
        """`/gate`: the checklist (`gate.text`, the CLI's form). With an id
        and pass or fail, a result recorded as the operator via Telegram:
        an http(s) word after the result is the evidence link, the rest the
        note."""
        from switchboard.core import gate

        if not arg:
            return f"{gate.text(self.core)}\n{gate.RECORD_HINT}"
        check, _, rest = arg.partition(" ")
        result, _, rest = rest.strip().partition(" ")
        link, note = None, rest.strip()
        first, _, after = note.partition(" ")
        if first.lower().startswith(("http://", "https://")):
            link, note = first, after.strip()
        try:
            r = gate.record(
                self.core, check, result, note=note, evidence_url=link,
                by="operator", via="telegram",
            )  # fmt: skip
        except gate.GateError as exc:
            return f"Not recorded: {exc}.\n{gate.RECORD_HINT}"
        return f"Recorded {r.check_id}: {r.result}.\n{gate.text(self.core)}"

    # end 034 Task 4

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
        # Pair Task 3: an operator gate on the parent task
        mid, item = self._gated(
            text,
            lambda _m: Event(
                "gate.helper_proposal", f"helper:{row.id}", row.parent_task_id,
                self._now(),
            ),
        )  # fmt: skip
        self.post(text, item=item, buttons=rendered.buttons, message_id=mid)
        # end Pair Task 3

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
                # Pair Task 3: it answers the operator's own message
                self._reply(render.render_telegram_digest(digest, self.base_url))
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
            run = await self.manager.stop(run_id, by="operator")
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
