"""Orchestrator wake loop with a scripted brain at the model boundary.

Failure modes pinned here:
1. The session id is not persisted -> every restart starts a fresh orchestrator
   with no memory of the chat (or the persisted id is reopened on every wake).
2. One transient CLI crash resets the session (too eager) - or errors never
   reset it (a poisoned session loops forever).
3. A wake that never returns blocks every later event; a hung brain.close()
   after a failure blocks it just the same.
4. A reset happens silently: I am not told the orchestrator lost its context.
5. The event that triggered the reset is lost without telling me.
6. A listener error (unknown id, deleted row, missing key) propagates into
   RunManager and breaks a question or a turn.
7. A listener awaits the brain, so a hung orchestrator blocks
   RunManager._notify and with it question delivery to Telegram.
8. An exception in one wake kills run_forever.
9. Events are processed out of order or concurrently.
10. A retry re-sends the identical prompt with a stale snapshot: the model
    cannot see that the first attempt partly ran and duplicates its work (PF3:
    retries carry RETRY_NOTE and a fresh snapshot).
"""

import asyncio
import contextlib

from switchboard.orchestrator.agent import (
    RESET_NOTE,
    RETRY_NOTE,
    SESSION_KEY,
    BrainReply,
    Orchestrator,
    WakeEvent,
)

HANG = "hang"


class FakeBrain:
    """Scripted model session. Each reply item is a BrainReply, an exception,
    HANG, or a zero-argument callable run first (a side effect of the turn)
    that returns one of those."""

    def __init__(self, replies=None, *, close_hangs: bool = False) -> None:
        self.opened: list[str | None] = []
        self.prompts: list[str] = []
        self.closed = 0
        self.replies = list(replies or [])
        self.close_hangs = close_hangs
        self.active = 0
        self.max_active = 0

    async def open(self, session_id):
        self.opened.append(session_id)

    async def ask(self, prompt):
        self.prompts.append(prompt)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            item = (
                self.replies.pop(0) if self.replies else BrainReply("s-1", False, "ok")
            )
            if callable(item):
                item = item()
            if item == HANG:
                await asyncio.Event().wait()
            if isinstance(item, BaseException):
                raise item
            await asyncio.sleep(0)  # yield, so overlapping wakes would show
            return item
        finally:
            self.active -= 1

    async def close(self):
        self.closed += 1
        if self.close_hangs:
            await asyncio.Event().wait()


def make(core, brain: FakeBrain, **kw) -> tuple[Orchestrator, list[str]]:
    warnings: list[str] = []

    async def warn(text: str) -> None:
        warnings.append(text)

    return Orchestrator(core, brain, warn_user=warn, **kw), warnings


async def test_wake_opens_a_session_and_persists_its_id(core) -> None:
    brain = FakeBrain([BrainReply("s-9", False, "ok")])
    orch, warnings = make(core, brain)
    await orch.handle(WakeEvent("user_message", "The user wrote:\nhi"))
    assert brain.opened == [None]
    assert brain.prompts[0].startswith("[user_message] The user wrote:\nhi\n\n")
    assert "Status snapshot:" in brain.prompts[0]
    assert '"pending_questions": []' in brain.prompts[0]
    assert core.get_kv(SESSION_KEY) == "s-9" and warnings == []


async def test_resumes_the_persisted_session_once(core) -> None:
    core.set_kv(SESSION_KEY, "s-old")
    brain = FakeBrain()
    orch, _ = make(core, brain)
    await orch.handle(WakeEvent("user_message", "x"))
    await orch.handle(WakeEvent("user_message", "y"))
    assert brain.opened == ["s-old"]


async def test_one_error_is_retried_without_a_reset(core) -> None:
    brain = FakeBrain([RuntimeError("cli crashed"), BrainReply("s-1", False, "ok")])
    orch, warnings = make(core, brain)
    await orch.handle(WakeEvent("user_message", "x"))
    assert len(brain.prompts) == 2
    assert brain.prompts[1] == RETRY_NOTE + brain.prompts[0]
    assert brain.opened == [None, None]  # reopened after the crash
    assert warnings == []
    assert core.events_for("orchestrator", "orchestrator") == []


async def test_retry_sees_a_fresh_snapshot_of_what_the_failed_attempt_did(
    core,
) -> None:
    def partly_ran():
        core.create_task("Half done", "app")
        return RuntimeError("crashed after create_task")

    brain = FakeBrain([partly_ran, BrainReply("s-1", False, "ok")])
    orch, _ = make(core, brain)
    await orch.handle(WakeEvent("user_message", "The user wrote:\nfix it"))
    assert "Half done" not in brain.prompts[0]
    assert brain.prompts[1].startswith(RETRY_NOTE + "[user_message] ")
    assert "Half done" in brain.prompts[1]


async def test_two_errors_reset_the_session_and_warn(core) -> None:
    core.set_kv(SESSION_KEY, "s-old")
    brain = FakeBrain(
        [
            BrainReply("s-old", True, "API error"),
            RuntimeError("again"),
            BrainReply("s-new", False, "ok"),
        ]
    )
    orch, warnings = make(core, brain)
    await orch.handle(WakeEvent("run_idle", "Run r_1 finished"))
    assert brain.opened == ["s-old", None]
    assert brain.prompts[1].startswith(RETRY_NOTE + "[run_idle] Run r_1 finished")
    assert brain.prompts[2].startswith(
        RESET_NOTE + RETRY_NOTE + "[run_idle] Run r_1 finished"
    )
    assert core.get_kv(SESSION_KEY) == "s-new"
    [event] = core.events_for("orchestrator", "orchestrator")
    assert event["kind"] == "orchestrator.session_reset"
    assert len(warnings) == 1 and "reset" in warnings[0]


async def test_hung_wake_times_out_and_resets(core) -> None:
    brain = FakeBrain([HANG, HANG, BrainReply("s-2", False, "ok")])
    orch, warnings = make(core, brain, wake_timeout=0.05)
    await asyncio.wait_for(orch.handle(WakeEvent("user_message", "x")), 5)
    assert len(brain.prompts) == 3 and brain.closed == 3
    assert len(warnings) == 1 and core.get_kv(SESSION_KEY) == "s-2"


async def test_hung_close_does_not_block_the_queue(core) -> None:
    brain = FakeBrain([HANG, HANG, HANG], close_hangs=True)
    orch, warnings = make(core, brain, wake_timeout=0.05)
    await asyncio.wait_for(orch.handle(WakeEvent("user_message", "x")), 5)
    assert len(brain.prompts) == 3
    assert len(warnings) == 2 and "dropped" in warnings[1]


async def test_event_is_reported_dropped_when_the_reset_fails_too(core) -> None:
    brain = FakeBrain([RuntimeError("1"), RuntimeError("2"), RuntimeError("3")])
    orch, warnings = make(core, brain)
    await orch.handle(WakeEvent("run_idle", "x"))
    assert len(warnings) == 2 and "dropped" in warnings[1]


async def test_listener_describes_events_and_never_raises(core) -> None:
    task = core.create_task("Fix readme", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "sb/x")
    core.set_run_status(run.id, "idle", summary="Updated README.md")
    orch, _ = make(core, FakeBrain())
    await orch.listener("run_idle", {"run_id": run.id})
    await orch.listener("task_start_failed", {"task_id": task.id, "error": "no tree"})
    q = core.raise_question(run.id, "decision", {"questions": []})
    await orch.listener("question", {"question_id": q.id})
    await orch.listener("question", {"question_id": "q_missing"})
    await orch.listener("run_idle", {})
    await orch.listener("something_else", {})
    events = [orch.queue.get_nowait() for _ in range(orch.queue.qsize())]
    assert [e.kind for e in events] == ["run_idle", "task_start_failed", "question"]
    assert "Updated README.md" in events[0].text and "Fix readme" in events[0].text
    assert "no tree" in events[1].text
    assert q.id in events[2].text and "sent to the user directly" in events[2].text


async def test_listener_returns_while_a_wake_is_hung(core) -> None:
    task = core.create_task("Fix readme", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "sb/x")
    brain = FakeBrain([HANG])
    orch, _ = make(core, brain)  # default 600 s timeout: the wake stays hung
    loop_task = asyncio.create_task(orch.run_forever())
    try:
        await orch.user_message("start")
        for _ in range(200):
            if brain.prompts:
                break
            await asyncio.sleep(0.01)
        assert brain.prompts, "the first wake never started"
        q = core.raise_question(run.id, "permission", {"tool": "Bash"})
        await asyncio.wait_for(orch.listener("question", {"question_id": q.id}), 1)
        assert orch.queue.qsize() == 1
    finally:
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task


async def test_run_forever_keeps_order_and_survives_a_failing_wake(
    core, monkeypatch
) -> None:
    brain = FakeBrain()
    orch, _ = make(core, brain)
    real_handle = orch.handle
    calls = []

    async def flaky(event):
        calls.append(event.text)
        if len(calls) == 1:
            raise RuntimeError("wake failed")
        await real_handle(event)

    monkeypatch.setattr(orch, "handle", flaky)
    loop_task = asyncio.create_task(orch.run_forever())
    try:
        for text in ("one", "two", "three", "four"):
            await orch.user_message(text)
        for _ in range(200):
            if len(brain.prompts) == 3:
                break
            await asyncio.sleep(0.01)
    finally:
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task
    assert [p.split("\n")[1] for p in brain.prompts] == ["two", "three", "four"]
    assert brain.max_active == 1
