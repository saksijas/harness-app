"""The orchestrator: one model session woken by one event at a time.

The model boundary is the OrchestratorBrain protocol (ClaudeBrain in
production, a scripted fake in tests). Everything the orchestrator knows comes
from core, so its session can be reset and re-seeded at any time. Questions
never depend on it: core routes them to the user independently, and the
listener only enqueues.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from switchboard.core.service import Core
from switchboard.core.snapshot import status_snapshot

log = logging.getLogger(__name__)

SESSION_KEY = "orchestrator.session_id"
WAKE_TIMEOUT_SECONDS = 600.0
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
    kind: str  # user_message | run_idle | task_start_failed | question
    text: str


class Orchestrator:
    def __init__(
        self,
        core: Core,
        brain: OrchestratorBrain,
        *,
        warn_user: Callable[[str], Awaitable[None]],
        wake_timeout: float = WAKE_TIMEOUT_SECONDS,
    ) -> None:
        self.core = core
        self.brain = brain
        self.warn_user = warn_user
        self.wake_timeout = wake_timeout
        self.queue: asyncio.Queue[WakeEvent] = asyncio.Queue()
        self._open = False

    # --- inputs ----------------------------------------------------------

    def submit(self, event: WakeEvent) -> None:
        self.queue.put_nowait(event)

    async def user_message(self, text: str) -> None:
        self.submit(WakeEvent("user_message", f"The user wrote:\n{text}"))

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
            task = self.core.get_task(run.task_id)
            return WakeEvent(
                "run_idle",
                f"Run {run.id} of task {task.id} ({task.title!r}) finished its turn "
                f"and is idle. Its summary:\n{self._idle_summary(run.id)}",
            )
        if kind == "task_start_failed":
            task = self.core.get_task(data["task_id"])
            return WakeEvent(
                "task_start_failed",
                f"Task {task.id} ({task.title!r}) could not start and is a draft "
                f"again: {data.get('error', '')}",
            )
        if kind == "question":
            q = self.core.get_question(data["question_id"])
            run = self.core.get_run(q.run_id)
            task = self.core.get_task(run.task_id)
            return WakeEvent(
                "question",
                f"A {q.kind} question {q.id} from run {run.id} (task {task.title!r}) "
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

    def _prompt(self, event: WakeEvent) -> str:
        snapshot = json.dumps(status_snapshot(self.core), sort_keys=True)
        return f"[{event.kind}] {event.text}\n\nStatus snapshot:\n{snapshot}"

    async def run_forever(self) -> None:
        while True:
            event = await self.queue.get()
            try:
                await self.handle(event)
            except Exception:
                log.exception("orchestrator wake for %s failed", event.kind)

    async def handle(self, event: WakeEvent) -> None:
        # Every attempt rebuilds the prompt: a retry must see a fresh snapshot
        # of whatever the failed attempt already did.
        if await self._attempt(event) or await self._attempt(event, RETRY_NOTE):
            return
        await self.reset("two consecutive errors")
        if not await self._attempt(event, RESET_NOTE + RETRY_NOTE):
            await self._warn(
                f"The orchestrator could not handle a {event.kind} event; it was "
                "dropped. Questions still reach you directly."
            )

    async def _attempt(self, event: WakeEvent, prefix: str = "") -> bool:
        try:
            prompt = prefix + self._prompt(event)
            async with asyncio.timeout(self.wake_timeout):
                if not self._open:
                    await self.brain.open(self.core.get_kv(SESSION_KEY))
                    self._open = True
                reply = await self.brain.ask(prompt)
        except Exception:
            log.exception("orchestrator wake for %s failed", event.kind)
            await self._close_brain()
            return False
        if reply.session_id:
            self.core.set_kv(SESSION_KEY, reply.session_id)
        if reply.is_error:
            log.warning("orchestrator turn ended in error: %s", reply.text[:500])
            return False
        return True

    async def reset(self, reason: str) -> None:
        await self._close_brain()
        self.core.set_kv(SESSION_KEY, None)
        self.core.record_event(
            "orchestrator", "orchestrator", "orchestrator.session_reset", reason=reason
        )
        await self._warn(
            f"Orchestrator session was reset ({reason}). It restarts from the "
            "current status; questions still reach you directly."
        )

    async def close(self) -> None:
        await self._close_brain()

    async def _close_brain(self) -> None:
        self._open = False
        try:
            async with asyncio.timeout(self.wake_timeout):
                await self.brain.close()
        except Exception:
            log.exception("closing the orchestrator session failed")

    async def _warn(self, text: str) -> None:
        try:
            async with asyncio.timeout(self.wake_timeout):
                await self.warn_user(text)
        except Exception:
            log.exception("could not warn the user")
