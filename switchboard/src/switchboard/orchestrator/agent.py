"""The orchestrator: one model session woken by one event at a time.

The model boundary is the OrchestratorBrain protocol (ClaudeBrain in
production, a scripted fake in tests). Everything the orchestrator knows comes
from core, so its session can be reset and re-seeded at any time. Questions
never depend on it: core routes them to the user independently, and the
listener only enqueues.
"""

import asyncio
import dataclasses
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from switchboard.config import RepoConfig  # M3c Task 10
from switchboard.core.models import agent_title  # M4L Task 6 (ruling D2)
from switchboard.core.service import Core
from switchboard.core.snapshot import status_snapshot
from switchboard.orchestrator.prompt import repos_entry  # M3c Task 10

log = logging.getLogger(__name__)

SESSION_KEY = "orchestrator.session_id"
LAST_USER_MSG_KEY = "orchestrator.last_user_msg"
WAKE_TIMEOUT_SECONDS = 600.0
# While degraded each event gets one short attempt: the session is known bad.
DEGRADED_TIMEOUT_SECONDS = 120.0
CLOSE_TIMEOUT_SECONDS = 30.0
RESET_NOTE = (
    "Your previous session was reset after errors. Everything you need is in "
    "the status snapshot below.\n\n"
)
RETRY_NOTE = (
    "The previous attempt at this event may have partly run; check the status "
    "snapshot before acting again.\n\n"
)


@dataclass(frozen=True)
class BrainReply:
    session_id: str | None
    is_error: bool
    text: str


class OrchestratorBrain(Protocol):
    async def open(self, session_id: str | None) -> None: ...
    async def ask(self, prompt: str) -> BrainReply: ...
    async def close(self) -> None: ...


@dataclass(frozen=True)
class WakeEvent:
    # user_message | run_idle | task_start_failed | question | events
    # | routine_question (M4 Task 13a)
    kind: str
    text: str
    message_rowid: int | None = None  # user_message: its messages rowid
    replayed: bool = False  # re-enqueued by recover(): may have partly run
    # M4 Task 16: a user_message wake's messages id (create_delivery reads it
    # through the WakeContext; never set on other kinds).
    message_id: str | None = None
    # end M4 Task 16
    # M4 final security review (I2): the routine questions this wake is
    # about (a routine_question wake: one; a merged events wake: each one's).
    question_ids: tuple[str, ...] = ()


# M4 Task 16: routine questions are informational wakes (they may share a
# wake with other info events; the snapshot lists the pending ones).
INFO_KINDS = ("run_idle", "question", "task_start_failed", "routine_question")
# end M4 Task 16


# M4 Task 16
@dataclass
class WakeContext:
    """What caused the turn in progress, shared by the Orchestrator (which
    alone sets it, in `_attempt`, around `brain.ask`) and OrchestratorTools
    (which only reads it). Outside a turn both fields are None, so a tool
    call that is not inside a wake is never a user-message wake.

    `kind == "user_message"` is what allows a delivery to start from chat
    (spec §11.4, D14); merged wakes are `events`, never a user message."""

    kind: str | None = None
    message_id: str | None = None
    # M4 final security review (I2): see WakeEvent.question_ids.
    question_ids: tuple[str, ...] = ()


# end M4 Task 16


def mark_user_message_handled(core: Core, rowid: int) -> None:
    """Advance the replay marker past `rowid` (it never moves backwards).

    Also used by the Telegram channel while the orchestrator is off: a message
    answered "orchestrator off" must not be replayed once it is enabled.
    """
    current = int(core.get_kv(LAST_USER_MSG_KEY) or 0)
    if rowid > current:
        core.set_kv(LAST_USER_MSG_KEY, str(rowid))


def _merge(events: list[WakeEvent]) -> WakeEvent:
    if len(events) == 1:
        return events[0]
    lines = "\n\n".join(f"[{e.kind}] {e.text}" for e in events)
    # M4 final security review (I2): the merged wake keeps every routine
    # question id, so the tools stay restricted for all of them.
    ids = tuple(dict.fromkeys(i for e in events for i in e.question_ids))
    return WakeEvent(
        "events", f"{len(events)} events since your last wake:\n{lines}",
        question_ids=ids,
    )  # fmt: skip


class Orchestrator:
    """One wake at a time, in order.

    Wiring (app.build): `recover()` runs before `run_forever()` and before the
    channels start polling, and every producer records its `user_to_orch`
    row and calls `user_message(text, message_id)` in the same event-loop
    step (no await in between), so the queue is in rowid order and a message
    that was queued or mid-wake when the process died is replayed on the next
    boot. While the orchestrator is disabled the Telegram channel advances
    the replay marker itself (`mark_user_message_handled`).

    A user message that cannot be handled because the orchestrator is
    unavailable is kept, not marked finished: it is re-submitted (as a retry)
    when a wake succeeds again, and replayed by `recover()` after a restart.
    The replay marker never moves past a message still queued or kept.
    """

    def __init__(
        self,
        core: Core,
        brain: OrchestratorBrain,
        *,
        warn_user: Callable[[str], Awaitable[None]],
        wake_timeout: float = WAKE_TIMEOUT_SECONDS,
        close_timeout: float = CLOSE_TIMEOUT_SECONDS,
        degraded_timeout: float = DEGRADED_TIMEOUT_SECONDS,
        # M3c Task 10: the live repo list, added to every wake's snapshot.
        repos: Callable[[], list[RepoConfig]] | None = None,
        # M4 Task 16: shared with OrchestratorTools (app.build).
        wake: WakeContext | None = None,
    ) -> None:
        self.wake = wake if wake is not None else WakeContext()  # M4 Task 16
        self.repos = repos  # M3c Task 10
        self.core = core
        self.brain = brain
        self.warn_user = warn_user
        self.wake_timeout = wake_timeout
        self.close_timeout = close_timeout
        self.degraded_timeout = degraded_timeout
        self.queue: asyncio.Queue[WakeEvent] = asyncio.Queue()
        self._open = False
        self._fresh = False  # after a reset: open a new session whatever kv says
        self._degraded = False
        # Rowids submitted (or kept) but not finished; they cap the marker.
        self._queued_rowids: set[int] = set()
        self._finished_rowid = 0
        self._kept: list[WakeEvent] = []  # user messages dropped while unavailable

    # M4 Task 13a
    @property
    def available(self) -> bool:
        """False while degraded: routine questions go to the operator at
        once (workflow/routine.RoutineRouter, escalate_overdue)."""
        return not self._degraded

    # end M4 Task 13a

    # --- inputs ----------------------------------------------------------

    def submit(self, event: WakeEvent) -> None:
        if event.message_rowid is not None:
            self._queued_rowids.add(event.message_rowid)
        self.queue.put_nowait(event)

    async def user_message(self, text: str, message_id: str | None = None) -> None:
        rowid = None
        if message_id is not None:
            try:
                rowid = self.core.message_rowid(message_id)
            except Exception:
                log.exception(
                    "unknown user message %s; it will not be replayed", message_id
                )
        # M4 Task 16: the wake carries the message id (create_delivery).
        self.submit(
            WakeEvent(
                "user_message",
                self._user_text(text, message_id),
                rowid,
                message_id=message_id,
            )
        )
        # end M4 Task 16

    @staticmethod
    def _user_text(text: str, message_id: str | None = None) -> str:
        # M4 Task 16: `[m_…]` names the message for create_delivery's
        # from_message_id; omitted when the id is unknown.
        head = f"[{message_id}] " if message_id is not None else ""
        return f"{head}The user wrote:\n{text}"
        # end M4 Task 16

    async def recover(self) -> None:
        """Re-enqueue user messages recorded after the last finished one.

        On the very first boot (no marker yet) existing history is adopted as
        handled instead of replayed.
        """
        try:
            raw = self.core.get_kv(LAST_USER_MSG_KEY)
            if raw is None:
                history = self.core.messages_after("user_to_orch", 0)
                last = self.core.message_rowid(history[-1].id) if history else 0
                self.core.set_kv(LAST_USER_MSG_KEY, str(last))
                return
            for message in self.core.messages_after("user_to_orch", int(raw)):
                rowid = self.core.message_rowid(message.id)
                if rowid in self._queued_rowids:
                    continue
                self.submit(
                    WakeEvent(
                        "user_message",
                        self._user_text(message.text, message.id),  # M4 Task 16
                        rowid,
                        replayed=True,
                        message_id=message.id,  # M4 Task 16
                    )
                )
        except Exception:
            log.exception("could not recover unhandled user messages")
            await self._warn(
                "The orchestrator could not check for messages lost in a restart; "
                "resend anything that got no reply."
            )

    async def listener(self, kind: str, data: dict[str, Any]) -> None:
        """RunManager listener. Never raises and never awaits the brain: it runs
        inside RunManager._notify, ahead of question delivery."""
        try:
            event = self._describe(kind, data)
            if event is not None:
                self.submit(event)
        except Exception:
            log.exception("orchestrator could not describe a %s event", kind)

    def _describe(self, kind: str, data: dict[str, Any]) -> WakeEvent | None:
        if kind == "run_idle":
            run = self.core.get_run(data["run_id"])
            # M4 Task 16: the engine owns step runs; the operator hears "PR
            # opened" or a question (D15), so no narration wake.
            if run.step_id is not None:
                return None
            # end M4 Task 16
            task = self.core.get_task(run.task_id)
            title = agent_title(task)  # M4L Task 6 (ruling D2)
            return WakeEvent(
                "run_idle",
                f"Run {run.id} of task {task.id} ({title!r}) finished its turn "
                f"and is idle. Its summary:\n{self._idle_summary(run.id)}",
            )
        if kind == "task_start_failed":
            task = self.core.get_task(data["task_id"])
            title = agent_title(task)  # M4L Task 6 (ruling D2)
            return WakeEvent(
                "task_start_failed",
                f"Task {task.id} ({title!r}) could not start and is a draft "
                f"again: {data.get('error', '')}",
            )
        if kind == "question":
            q = self.core.get_question(data["question_id"])
            # M4 Task 16: a workflow question (no run) went to the operator;
            # the orchestrator cannot answer it, so no wake.
            if q.run_id is None:
                return None
            # end M4 Task 16
            # M4 Task 13a: a routine question is the orchestrator's to answer
            # or escalate (spec §10.4); the wake names the brief and plan.
            if q.kind == "routine" and q.run_id is not None:
                from switchboard.workflow.routine import wake_text

                return WakeEvent(
                    "routine_question", wake_text(self.core, q), question_ids=(q.id,)
                )
            # end M4 Task 13a
            run = self.core.get_run(q.run_id)
            # M4 Wave 3 review B (M1): any other question of a step run went
            # to the operator; the engine drives step runs, so no wake.
            if run.step_id is not None:
                return None
            task = self.core.get_task(run.task_id)
            title = agent_title(task)  # M4L Task 6 (ruling D2)
            return WakeEvent(
                "question",
                f"A {q.kind} question {q.id} from run {run.id} (task {title!r}) "
                "was sent to the user directly. You cannot answer it; do not relay "
                "it again.",
            )
        return None

    def _idle_summary(self, run_id: str) -> str:
        for event in reversed(self.core.events_for("run", run_id)):
            if event["kind"] == "run.status" and event.get("status") == "idle":
                return str(event.get("summary", ""))[:1500]
        return ""

    # --- the loop --------------------------------------------------------

    def _prompt(self, event: WakeEvent, *, retry: bool, reset: bool) -> str:
        data = status_snapshot(self.core)
        if self.repos is not None:  # M3c Task 10
            data.update(repos_entry(self.repos()))
        snapshot = json.dumps(data, sort_keys=True)
        head = (RESET_NOTE if reset else "") + (
            RETRY_NOTE if retry or event.replayed else ""
        )
        return f"{head}[{event.kind}] {event.text}\n\nStatus snapshot:\n{snapshot}"

    async def run_forever(self) -> None:
        while True:
            batch = [await self.queue.get()]
            while not self.queue.empty():
                batch.append(self.queue.get_nowait())
            # User messages are never merged and go before informational
            # events; consecutive informational events share one wake (the
            # snapshot is fresh anyway).
            users = [e for e in batch if e.kind not in INFO_KINDS]
            infos = [e for e in batch if e.kind in INFO_KINDS]
            for event in [*users, *([_merge(infos)] if infos else [])]:
                try:
                    await self.handle(event)
                except Exception:
                    log.exception("orchestrator wake for %s failed", event.kind)

    async def handle(self, event: WakeEvent) -> None:
        try:
            handled = await self._handle(event)
        except Exception:
            log.exception("orchestrator wake for %s failed", event.kind)
            handled = True  # an unexpected bug, not an outage: do not loop on it
            if not self._degraded:
                await self._warn(
                    f"The orchestrator could not handle a {event.kind} event; it "
                    "was dropped. Questions still reach you directly."
                )
        if not handled and event.kind == "user_message":
            # Kept, not finished: re-submitted on recovery, replayed on restart.
            self._kept.append(event)
            return
        # Not reached on cancellation: an unfinished message is replayed.
        if event.message_rowid is not None:
            self._mark_finished(event.message_rowid)

    async def _handle(self, event: WakeEvent) -> bool:
        """Run one wake; False when the orchestrator is unavailable."""
        if self._degraded:
            # The session was already reset when this outage began and has not
            # had a good turn since: one short attempt, no reset, no warning.
            if await self._attempt(event, timeout=self.degraded_timeout):
                await self._succeeded()
                return True
            log.warning(
                "orchestrator still unavailable; could not handle %s", event.kind
            )
            return False
        # The error count is per event by design: two errors on one event
        # reset the session; errors on different events never add up.
        if await self._attempt(event) or await self._attempt(event, retry=True):
            return True
        await self.reset("two consecutive errors", notify=False)
        if await self._attempt(event, retry=True, reset=True):
            await self._warn(
                "Orchestrator session was reset (two consecutive errors). It "
                "restarts from the current status; questions still reach you "
                "directly."
            )
            return True
        self._degraded = True
        lost = (
            "your message was kept and will be handled when it recovers"
            if event.kind == "user_message"
            else f"a {event.kind} event was dropped"
        )
        await self._warn(
            f"The orchestrator is unavailable even after a session reset: {lost}. "
            "Questions still reach you directly; you will hear when it recovers."
        )
        return False

    async def _succeeded(self) -> None:
        if not self._degraded:
            return
        self._degraded = False
        await self._warn("The orchestrator recovered and is handling events.")
        # Kept messages go first, ahead of anything queued meanwhile.
        kept, self._kept = self._kept, []
        waiting = [self.queue.get_nowait() for _ in range(self.queue.qsize())]
        for event in kept:
            self.queue.put_nowait(dataclasses.replace(event, replayed=True))
        for event in waiting:
            self.queue.put_nowait(event)

    def _mark_finished(self, rowid: int) -> None:
        self._queued_rowids.discard(rowid)
        self._finished_rowid = max(self._finished_rowid, rowid)
        target = self._finished_rowid
        if self._queued_rowids:  # an older message is still queued or kept
            target = min(target, min(self._queued_rowids) - 1)
        try:
            mark_user_message_handled(self.core, target)
        except Exception:
            log.exception("could not mark user message %s handled", rowid)

    async def _attempt(
        self,
        event: WakeEvent,
        *,
        retry: bool = False,
        reset: bool = False,
        timeout: float | None = None,
    ) -> bool:
        try:
            prompt = self._prompt(event, retry=retry, reset=reset)
            async with asyncio.timeout(timeout or self.wake_timeout):
                if not self._open:
                    resume = None if self._fresh else self.core.get_kv(SESSION_KEY)
                    await self.brain.open(resume)
                    self._open = True
                # M4 Task 16: the tools see this wake only during the turn.
                self.wake.kind = event.kind
                self.wake.message_id = (
                    event.message_id if event.kind == "user_message" else None
                )
                self.wake.question_ids = event.question_ids  # final review (I2)
                try:
                    reply = await self.brain.ask(prompt)
                finally:
                    self.wake.kind = self.wake.message_id = None
                    self.wake.question_ids = ()
                # end M4 Task 16
            if reply.session_id:
                self.core.set_kv(SESSION_KEY, reply.session_id)
                self._fresh = False
        except Exception:
            log.exception("orchestrator wake for %s failed", event.kind)
            await self._close_brain()
            return False
        if reply.is_error:
            log.warning("orchestrator turn ended in error: %s", reply.text[:500])
            return False
        return True

    async def reset(self, reason: str, *, notify: bool = True) -> None:
        await self._close_brain()
        self._fresh = True
        try:
            self.core.set_kv(SESSION_KEY, None)
        except Exception:
            log.exception("could not clear the orchestrator session id")
        try:
            self.core.record_event(
                "orchestrator",
                "orchestrator",
                "orchestrator.session_reset",
                reason=reason,
            )
        except Exception:
            log.exception("could not record the orchestrator reset")
        if notify:
            await self._warn(
                f"Orchestrator session was reset ({reason}). It restarts from the "
                "current status; questions still reach you directly."
            )

    async def close(self) -> None:
        await self._close_brain()

    async def _close_brain(self) -> None:
        self._open = False
        try:
            async with asyncio.timeout(self.close_timeout):
                await self.brain.close()
        except Exception:
            log.exception("closing the orchestrator session failed")

    async def _warn(self, text: str) -> None:
        try:
            async with asyncio.timeout(self.close_timeout):
                await self.warn_user(text)
        except Exception:
            log.exception("could not warn the user")
