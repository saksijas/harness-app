"""078: the orchestrator recovers on its own after a usage-limit reset.

Failure modes, written before the code:
1. a wake that arrives while every account is at its limit (a run went
   idle, a question was raised) is dropped, so nobody narrates it once the
   limit resets;
2. the kept wakes live only in memory: a restart during the outage loses
   them;
3. nothing replays them until the operator writes (no timer at the
   account's reset, only when every account is down);
4. a replay narrates something that has moved on meanwhile (the task was
   closed, the question answered, the run ended), or a wake older than
   12 hours, or the same wake twice;
5. the replay is silent (the operator never learns the orchestrator caught
   up), or it pushes to the phone;
6. user messages change: persisted twice (the replay marker already keeps
   them), dropped by the age cap, or no longer replayed in order.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest

from switchboard.core import account_state as st
from switchboard.core import capacity
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.orchestrator.account import OrchestratorAccounts
from switchboard.orchestrator.agent import (
    KEPT_WAKES_KEY,
    BrainReply,
    Orchestrator,
    WakeEvent,
)
from tests.test_orchestrator import FakeBrain

NOW = datetime(2026, 11, 11, 9, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.t = NOW

    def __call__(self) -> datetime:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def core(tmp_path, clock) -> Core:
    return Core(connect(tmp_path / "db.sqlite"), clock)


def setup(core: Core, config) -> OrchestratorAccounts:
    capacity.sync_accounts(core, config.accounts)
    return OrchestratorAccounts(core, config, lambda account: None)


def cool(core: Core, alias: str, hours: float) -> None:
    until = core.clock() + timedelta(hours=hours)
    st.set_typed_cooldown(core, alias, until, "session", "session limit")


def make(core, accounts, brain=None, *, replay=True):
    warnings: list[str] = []

    async def warn(text: str) -> None:
        warnings.append(text)

    orch = Orchestrator(
        core,
        brain or FakeBrain(),
        warn_user=warn,
        accounts=accounts,
        replay_after_limit=replay,
    )
    return orch, warnings


def idle_run(core: Core):
    task = core.create_task("Fix readme", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "sb/x")
    core.set_run_status(run.id, "idle", summary="Updated README.md")
    return task, run


async def described(orch: Orchestrator, kind: str, data: dict) -> WakeEvent:
    await orch.listener(kind, data)
    return orch.queue.get_nowait()


def drain(orch: Orchestrator) -> list[WakeEvent]:
    return [orch.queue.get_nowait() for _ in range(orch.queue.qsize())]


def feed_notices(core: Core) -> list[str]:
    return [
        r["text"]
        for r in core.conn.execute(
            "SELECT text FROM messages WHERE direction = 'core_to_user'"
            " AND kind = 'notice' AND channel = 'web' ORDER BY rowid"
        )
    ]


def stored(core: Core) -> list[dict]:
    raw = core.get_kv(KEPT_WAKES_KEY)
    return json.loads(raw) if raw else []


async def test_run_idle_is_kept_while_limited_and_replayed_at_the_reset(
    core, config, clock
) -> None:
    accounts = setup(core, config)
    _, run = idle_run(core)
    brain = FakeBrain(
        [
            BrainReply(None, True, "You've hit your session limit", limited=True),
            BrainReply(None, True, "You've hit your session limit", limited=True),
        ]
    )
    orch, _ = make(core, accounts, brain)
    try:
        await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
        # both accounts hit their limit mid-turn: the wake is kept, not dropped
        assert [e.kind for e in orch._kept] == ["run_idle"]
        assert [w["kind"] for w in stored(core)] == ["run_idle"]
        # a recovery timer is armed at each limited account's reset
        assert set(orch._reset_timers) == {"claude-a", "claude-b"}
        clock.t = NOW + timedelta(hours=6)  # every cooldown has expired
        orch._limit_reset_fired("claude-a")
        replayed = drain(orch)
        assert [e.kind for e in replayed] == ["run_idle"]
        assert replayed[0].replayed and run.id in replayed[0].text
        assert orch._kept == [] and core.get_kv(KEPT_WAKES_KEY) is None
        assert feed_notices(core) == [
            "Recovered after the claude-a limit reset: replayed 1 wake "
            "(0 dropped as stale)."
        ]
    finally:
        await orch.close()


async def test_timer_fire_while_still_limited_replays_nothing(core, config) -> None:
    accounts = setup(core, config)
    cool(core, "claude-a", 2)
    cool(core, "claude-b", 2)
    _, run = idle_run(core)
    orch, _ = make(core, accounts)
    try:
        await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
        orch._limit_reset_fired("claude-a")  # fired early: still cooling
        assert drain(orch) == [] and len(orch._kept) == 1
        assert "claude-a" in orch._reset_timers  # armed again
    finally:
        await orch.close()


async def test_a_wake_whose_task_closed_is_dropped_as_stale(
    core, config, clock
) -> None:
    accounts = setup(core, config)
    cool(core, "claude-a", 2)
    cool(core, "claude-b", 2)
    task, run = idle_run(core)
    other = core.create_task("Other", "app")
    orch, _ = make(core, accounts)
    try:
        await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
        await orch.handle(
            await described(
                orch, "task_start_failed", {"task_id": other.id, "error": "no tree"}
            )
        )
        assert len(orch._kept) == 2
        core.set_task_status(task.id, "cancelled")
        clock.t = NOW + timedelta(hours=3)
        orch._limit_reset_fired("claude-b")
        assert [e.kind for e in drain(orch)] == ["task_start_failed"]
        assert feed_notices(core) == [
            "Recovered after the claude-b limit reset: replayed 1 wake "
            "(1 dropped as stale)."
        ]
    finally:
        await orch.close()


async def test_answered_question_and_duplicates_are_not_replayed(
    core, config, clock
) -> None:
    accounts = setup(core, config)
    cool(core, "claude-a", 2)
    cool(core, "claude-b", 2)
    _, run = idle_run(core)
    _, asking = idle_run(core)
    q = core.raise_question(asking.id, "permission", {"tool": "Bash"})
    orch, _ = make(core, accounts)
    try:
        await orch.handle(await described(orch, "question", {"question_id": q.id}))
        await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
        await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
        assert len(orch._kept) == 2  # the repeat run_idle folded when kept
        core.answer_question(q.id, {"behavior": "allow"}, by="user", via="web")
        clock.t = NOW + timedelta(hours=3)
        orch._limit_reset_fired("claude-a")
        assert [e.kind for e in drain(orch)] == ["run_idle"]  # coalesced, once
    finally:
        await orch.close()


async def test_kept_wakes_survive_a_restart(core, config, clock) -> None:
    accounts = setup(core, config)
    cool(core, "claude-a", 2)
    cool(core, "claude-b", 2)
    _, run = idle_run(core)
    orch, _ = make(core, accounts)
    await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
    await orch.close()
    kept_at = stored(core)[0]["kept_at"]
    # the daemon restarts after the reset
    clock.t = NOW + timedelta(hours=3)
    again, _ = make(core, setup(core, config))
    await again.recover()
    replayed = drain(again)
    assert [e.kind for e in replayed] == ["run_idle"]
    assert replayed[0].replayed and replayed[0].kept_at == kept_at
    assert replayed[0].subject.startswith(f"run:{run.id}@")
    assert core.get_kv(KEPT_WAKES_KEY) is None


async def test_wakes_older_than_twelve_hours_are_dropped(core, config, clock) -> None:
    accounts = setup(core, config)
    cool(core, "claude-a", 13)
    cool(core, "claude-b", 13)
    _, run = idle_run(core)
    orch, _ = make(core, accounts)
    try:
        await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
        clock.t = NOW + timedelta(hours=13, minutes=1)
        orch._limit_reset_fired("claude-a")
        assert drain(orch) == []
        assert feed_notices(core) == [
            "Recovered after the claude-a limit reset: replayed 0 wakes "
            "(1 dropped as stale)."
        ]
    finally:
        await orch.close()


async def test_all_accounts_down_path_still_flushes(core, config, clock) -> None:
    accounts = setup(core, config)
    cool(core, "claude-a", 2)
    cool(core, "claude-b", 3)
    _, run = idle_run(core)
    orch, warnings = make(core, accounts)
    try:
        row = core.record_message("user_to_orch", "web", "hello")
        await orch.user_message("hello", row.id)
        await orch.handle(orch.queue.get_nowait())
        await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
        assert len(warnings) == 1 and "No Claude account is ready" in warnings[0]
        assert orch._timer is not None  # the all-down timer is armed
        clock.t = NOW + timedelta(hours=2, minutes=1)
        orch._timer_fired()
        assert [e.kind for e in drain(orch)] == ["user_message", "run_idle"]
    finally:
        await orch.close()


async def test_user_messages_behave_as_before(core, config, clock) -> None:
    accounts = setup(core, config)
    cool(core, "claude-a", 2)
    cool(core, "claude-b", 2)
    orch, _ = make(core, accounts)
    try:
        row = core.record_message("user_to_orch", "web", "hello")
        await orch.user_message("hello", row.id)
        await orch.handle(orch.queue.get_nowait())
        assert [e.kind for e in orch._kept] == ["user_message"]
        # the replay marker keeps it, not the kv: never replayed twice
        assert stored(core) == []
        clock.t = NOW + timedelta(hours=13)  # the 12-hour cap never drops it
        orch._limit_reset_fired("claude-a")
        replayed = drain(orch)
        assert [e.kind for e in replayed] == ["user_message"] and replayed[0].replayed
        assert feed_notices(core) == []  # only user messages: no notice
    finally:
        await orch.close()


async def test_replay_off_drops_non_user_wakes_as_before(core, config) -> None:
    accounts = setup(core, config)
    cool(core, "claude-a", 2)
    cool(core, "claude-b", 2)
    _, run = idle_run(core)
    orch, _ = make(core, accounts, replay=False)
    try:
        await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
        assert orch._kept == [] and stored(core) == []
    finally:
        await orch.close()


def test_replay_after_limit_is_on_by_default() -> None:
    from switchboard.config import Settings

    assert Settings.model_fields["orchestrator_replay_after_limit"].default is True


# 078 review fixes


async def test_all_down_timer_with_nothing_usable_rearms_without_a_notice(
    core, config, clock
) -> None:
    accounts = setup(core, config)
    cool(core, "claude-a", 72)  # a weekly limit: days, not an hour
    cool(core, "claude-b", 72)
    _, run = idle_run(core)
    orch, _ = make(core, accounts)
    try:
        await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
        first = orch._timer
        assert first is not None
        clock.t = NOW + timedelta(hours=1)  # the hourly cap fires: still down
        orch._timer_fired()
        assert drain(orch) == [] and len(orch._kept) == 1
        assert orch._timer is not None and orch._timer is not first  # re-armed
        assert feed_notices(core) == []
    finally:
        await orch.close()


async def test_degraded_recovery_posts_no_limit_notice(core, config, clock) -> None:
    accounts = setup(core, config)
    cool(core, "claude-a", 2)
    cool(core, "claude-b", 2)
    _, run = idle_run(core)
    orch, _ = make(core, accounts)
    try:
        await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
        orch._degraded = True
        clock.t = NOW + timedelta(hours=3)
        await orch._succeeded()
        assert [e.kind for e in drain(orch)] == ["run_idle"]
        assert all("limit reset" not in n for n in feed_notices(core))
    finally:
        await orch.close()


async def test_a_run_idle_from_an_older_turn_is_dropped(core, config, clock) -> None:
    accounts = setup(core, config)
    cool(core, "claude-a", 2)
    cool(core, "claude-b", 2)
    _, run = idle_run(core)
    orch, _ = make(core, accounts)
    try:
        await orch.handle(await described(orch, "run_idle", {"run_id": run.id}))
        # the operator resumed the run during the limit; it went idle again
        core.set_run_status(run.id, "running")
        core.set_run_status(run.id, "idle", summary="second turn")
        clock.t = NOW + timedelta(hours=3)
        orch._limit_reset_fired("claude-a")
        assert drain(orch) == []
        assert "(1 dropped as stale)" in feed_notices(core)[0]
    finally:
        await orch.close()


async def test_keep_coalesces_and_caps_at_200(core, config, caplog) -> None:
    accounts = setup(core, config)
    orch, _ = make(core, accounts)
    try:
        orch._keep(WakeEvent("plan_run", "013: Core runs a plan task"))
        orch._keep(WakeEvent("plan_run", "013: Core runs a plan task"))
        assert len(orch._kept) == 1  # one wake, kept once
        for i in range(205):
            orch._keep(WakeEvent("run_idle", f"wake {i}", subject=f"run:r{i}"))
        assert len(orch._kept) == 200 and len(stored(core)) == 200
        texts = [e.text for e in orch._kept]
        assert texts[0] == "wake 5" and texts[-1] == "wake 204"  # oldest dropped
        assert "kept wakes over the cap" in caplog.text
    finally:
        await orch.close()


async def test_a_transient_error_keeps_the_wake(core, config, monkeypatch) -> None:
    accounts = setup(core, config)
    _, run = idle_run(core)
    orch, _ = make(core, accounts)
    try:
        event = await described(orch, "run_idle", {"run_id": run.id})

        def broken(*a):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(core, "get_run", broken)
        assert orch._stale(event, core.clock()) is False
        monkeypatch.undo()
        gone = WakeEvent("run_idle", "x", subject="run:r_missing@1")
        assert orch._stale(gone, core.clock()) is True
    finally:
        await orch.close()
