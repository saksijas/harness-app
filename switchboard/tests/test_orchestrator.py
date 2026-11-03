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
11. A user message dropped while the orchestrator is unavailable is marked
    handled, so it is never answered: not on recovery, not after a restart
    (ruling final #2). Or it is replayed twice, or the replay marker moves past
    it when a later message succeeds first.
12. While degraded every event still costs two full wake timeouts.
"""

import asyncio
import contextlib

from switchboard.orchestrator.agent import (
    LAST_USER_MSG_KEY,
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
    # M4S final fix C, a deliberate change: a user message (was run_idle).
    # Only the user's own session is resumed and reset; a non-user wake runs
    # in fresh sessions (tests/test_m4s_wake_sessions.py).
    await orch.handle(WakeEvent("user_message", "Run r_1 finished"))
    assert brain.opened == ["s-old", None]
    assert brain.prompts[1].startswith(
        RETRY_NOTE + "[user_message] Run r_1 finished"
    )
    assert brain.prompts[2].startswith(
        RESET_NOTE + RETRY_NOTE + "[user_message] Run r_1 finished"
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
    orch, warnings = make(core, brain, wake_timeout=0.05, close_timeout=0.05)
    await asyncio.wait_for(orch.handle(WakeEvent("user_message", "x")), 5)
    assert len(brain.prompts) == 3
    assert len(warnings) == 1 and "unavailable" in warnings[0]


async def test_close_has_its_own_short_timeout(core) -> None:
    brain = FakeBrain([RuntimeError("1"), BrainReply("s-1", False, "ok")])
    brain.close_hangs = True
    orch, _ = make(core, brain, close_timeout=0.05)  # wake timeout stays 600 s
    await asyncio.wait_for(orch.handle(WakeEvent("user_message", "x")), 5)
    assert len(brain.prompts) == 2


async def test_degraded_mode_warns_once_and_reports_recovery(core) -> None:
    core.set_kv(SESSION_KEY, "s-old")
    fail = [RuntimeError("down")] * 4
    brain = FakeBrain([*fail, BrainReply("s-up", False, "ok")])
    orch, warnings = make(core, brain)
    await orch.handle(WakeEvent("run_idle", "first"))  # 2 errors, reset, error
    assert len(brain.prompts) == 3
    assert len(warnings) == 1
    assert "unavailable" in warnings[0] and "dropped" in warnings[0]
    await orch.handle(WakeEvent("run_idle", "second"))  # 1 error, no reset
    assert len(brain.prompts) == 4 and len(warnings) == 1
    # M4S final fix C, a deliberate change: a run_idle wake's three attempts
    # are fresh sessions, so nothing is reset (was: one session_reset) and
    # the user's session id is never replaced by a non-user wake's (was:
    # "s-up"). The user wake's reset: test_two_errors_reset_the_session_and_warn.
    resets = core.events_for("orchestrator", "orchestrator")
    assert [e["kind"] for e in resets] == []
    await orch.handle(WakeEvent("run_idle", "third"))
    assert len(warnings) == 2 and "recovered" in warnings[1]
    assert core.get_kv(SESSION_KEY) == "s-old"
    # end M4S final fix C
    await orch.handle(WakeEvent("run_idle", "fourth"))
    assert len(warnings) == 2


async def test_failed_session_bookkeeping_still_resets_and_warns(
    core, monkeypatch
) -> None:
    core.set_kv(SESSION_KEY, "s-old")
    real_set_kv = core.set_kv

    def set_kv(key, value):
        if key == SESSION_KEY and value is None:
            raise RuntimeError("disk I/O error")
        real_set_kv(key, value)

    def record_event(*args, **kw):
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(core, "set_kv", set_kv)
    monkeypatch.setattr(core, "record_event", record_event)
    brain = FakeBrain(
        [RuntimeError("1"), RuntimeError("2"), BrainReply("s-new", False, "ok")]
    )
    orch, warnings = make(core, brain)
    # M4S final fix C, a deliberate change: a user message (was run_idle);
    # only the user's session is resumed and reset.
    await orch.handle(WakeEvent("user_message", "x"))
    # reopened after each crash; after the reset the old session is not resumed
    assert brain.opened == ["s-old", "s-old", None]
    assert len(warnings) == 1 and "reset" in warnings[0]
    assert core.get_kv(SESSION_KEY) == "s-new"


async def test_session_id_write_failure_is_an_error_not_a_silent_drop(
    core, monkeypatch
) -> None:
    def set_runtime(*args):
        raise RuntimeError("database is locked")

    # 051 Task 2: the session id is written by chat_sessions.set_runtime
    from switchboard.core import chat_sessions

    monkeypatch.setattr(chat_sessions, "set_runtime", set_runtime)
    # end 051 Task 2
    orch, warnings = make(core, FakeBrain())
    # M4S final fix C, a deliberate change: a user message (was run_idle):
    # only the user's session id is ever written.
    await orch.handle(WakeEvent("user_message", "x"))
    assert len(warnings) == 1 and "unavailable" in warnings[0]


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


async def test_informational_events_coalesce_and_user_messages_go_first(
    core,
) -> None:
    brain = FakeBrain()
    orch, _ = make(core, brain)
    orch.submit(WakeEvent("run_idle", "info-1"))
    await orch.user_message("user-1")
    orch.submit(WakeEvent("question", "info-2"))
    orch.submit(WakeEvent("task_start_failed", "info-3"))
    await orch.user_message("user-2")
    loop_task = asyncio.create_task(orch.run_forever())
    try:
        for _ in range(200):
            if len(brain.prompts) == 3:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)  # no fourth wake may follow
    finally:
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task
    assert len(brain.prompts) == 3
    assert brain.prompts[0].startswith("[user_message] The user wrote:\nuser-1")
    assert brain.prompts[1].startswith("[user_message] The user wrote:\nuser-2")
    merged = brain.prompts[2].split("\n\nStatus snapshot:")[0]
    assert "[run_idle] info-1" in merged
    assert merged.index("info-1") < merged.index("info-2") < merged.index("info-3")
    assert "user-" not in merged


async def test_messages_after_reads_one_direction_in_insertion_order(core) -> None:
    a = core.record_message("user_to_orch", "telegram", "a")
    core.record_message("orch_to_user", "telegram", "reply")
    b = core.record_message("user_to_orch", "web", "b")
    assert [m.id for m in core.messages_after("user_to_orch", 0)] == [a.id, b.id]
    after_a = core.messages_after("user_to_orch", core.message_rowid(a.id))
    assert [m.id for m in after_a] == [b.id]


async def test_user_message_lost_mid_wake_is_replayed_once_after_restart(
    core,
) -> None:
    # Boot 1: recover() runs at startup (Task 11), then one message is handled
    # and a second is mid-wake when the process dies.
    brain = FakeBrain([BrainReply("s-1", False, "ok"), HANG])
    orch, _ = make(core, brain)
    await orch.recover()
    assert orch.queue.qsize() == 0
    done = core.record_message("user_to_orch", "telegram", "first")
    lost = core.record_message("user_to_orch", "telegram", "second")
    loop_task = asyncio.create_task(orch.run_forever())
    try:
        await orch.user_message("first", done.id)
        await orch.user_message("second", lost.id)
        for _ in range(200):
            if len(brain.prompts) == 2:
                break
            await asyncio.sleep(0.01)
        assert len(brain.prompts) == 2
    finally:
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task

    # Boot 2: only the unfinished message comes back, once, flagged as a retry.
    brain2 = FakeBrain()
    orch2, _ = make(core, brain2)
    await orch2.recover()
    await orch2.recover()
    assert orch2.queue.qsize() == 1
    event = orch2.queue.get_nowait()
    await orch2.handle(event)
    # M4 Task 16: a user wake names its message id (`[m_…]`).
    assert brain2.prompts[0].startswith(
        RETRY_NOTE + f"[user_message] [{lost.id}] The user wrote:\nsecond"
    )

    # Boot 3: nothing left to replay.
    orch3, _ = make(core, FakeBrain())
    await orch3.recover()
    assert orch3.queue.qsize() == 0


async def _degrade(core, brain_replies, **kw):
    """An orchestrator that just entered degraded mode on an informational event."""
    fail = [RuntimeError("down")] * 3
    brain = FakeBrain([*fail, *brain_replies])
    orch, warnings = make(core, brain, **kw)
    await orch.recover()
    await orch.handle(WakeEvent("run_idle", "first"))
    assert len(brain.prompts) == 3 and len(warnings) == 1
    return orch, brain, warnings


async def test_dropped_user_message_is_kept_and_replayed_after_restart(core) -> None:
    brain = FakeBrain([RuntimeError("1"), RuntimeError("2"), RuntimeError("3")])
    orch, warnings = make(core, brain)
    await orch.recover()  # first boot: adopts the (empty) history
    m = core.record_message("user_to_orch", "telegram", "hello")
    marker = core.get_kv(LAST_USER_MSG_KEY)
    await orch.user_message("hello", m.id)
    await orch.handle(orch.queue.get_nowait())
    assert len(warnings) == 1 and "unavailable" in warnings[0]
    assert "your message" in warnings[0] and "dropped" not in warnings[0]
    assert core.get_kv(LAST_USER_MSG_KEY) == marker  # not marked finished
    # Restart during the outage: the message comes back, once, as a retry.
    brain2 = FakeBrain()
    orch2, _ = make(core, brain2)
    await orch2.recover()
    await orch2.recover()
    assert orch2.queue.qsize() == 1
    await orch2.handle(orch2.queue.get_nowait())
    assert brain2.prompts[0].startswith(  # M4 Task 16: the `[m_…]` prefix
        RETRY_NOTE + f"[user_message] [{m.id}] The user wrote:\nhello"
    )
    orch3, _ = make(core, FakeBrain())
    await orch3.recover()
    assert orch3.queue.qsize() == 0


async def test_user_message_dropped_while_degraded_is_resubmitted_on_recovery(
    core,
) -> None:
    orch, brain, warnings = await _degrade(
        core, [RuntimeError("still down"), BrainReply("s-up", False, "ok")]
    )
    m = core.record_message("user_to_orch", "telegram", "deploy it")
    await orch.user_message("deploy it", m.id)
    await orch.handle(orch.queue.get_nowait())
    assert len(brain.prompts) == 4  # one attempt while degraded, not two
    assert orch.queue.empty() and len(warnings) == 1
    marker = core.get_kv(LAST_USER_MSG_KEY)
    assert int(marker) < core.message_rowid(m.id)
    orch.submit(WakeEvent("run_idle", "probe"))  # this wake succeeds
    later = WakeEvent("run_idle", "later")
    orch.submit(later)
    await orch.handle(orch.queue.get_nowait())
    assert "recovered" in warnings[-1]
    # The kept message is re-submitted once, ahead of what was already queued.
    assert orch.queue.qsize() == 2
    replay = orch.queue.get_nowait()
    assert orch.queue.get_nowait() is later
    assert replay.replayed and replay.message_rowid == core.message_rowid(m.id)
    await orch.handle(replay)
    assert brain.prompts[-1].startswith(  # M4 Task 16: the `[m_…]` prefix
        RETRY_NOTE + f"[user_message] [{m.id}] The user wrote:\ndeploy it"
    )
    assert core.get_kv(LAST_USER_MSG_KEY) == str(core.message_rowid(m.id))
    await orch.handle(WakeEvent("run_idle", "again"))
    assert orch.queue.empty()  # nothing re-submitted twice


async def test_marker_never_passes_a_kept_message(core) -> None:
    orch, _, _ = await _degrade(core, [RuntimeError("still down")])
    kept = core.record_message("user_to_orch", "telegram", "one")
    await orch.user_message("one", kept.id)
    await orch.handle(orch.queue.get_nowait())
    marker = core.get_kv(LAST_USER_MSG_KEY)
    newer = core.record_message("user_to_orch", "telegram", "two")
    await orch.user_message("two", newer.id)
    await orch.handle(orch.queue.get_nowait())  # succeeds: recovery
    assert core.get_kv(LAST_USER_MSG_KEY) == marker  # "one" still unhandled
    await orch.handle(orch.queue.get_nowait())  # the replay of "one"
    assert core.get_kv(LAST_USER_MSG_KEY) == str(core.message_rowid(newer.id))


async def test_degraded_mode_uses_one_short_attempt(core) -> None:
    orch, brain, _ = await _degrade(core, [HANG], degraded_timeout=0.05)
    assert orch.wake_timeout == 600
    m = core.record_message("user_to_orch", "telegram", "x")
    await orch.user_message("x", m.id)
    await asyncio.wait_for(orch.handle(orch.queue.get_nowait()), 5)
    assert len(brain.prompts) == 4
