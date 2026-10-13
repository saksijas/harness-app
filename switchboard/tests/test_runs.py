import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from switchboard.core import account_state as st
from switchboard.core import capacity, worktrees
from switchboard.core import runs as runs_mod
from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import AlreadyAnswered, Core
from switchboard.core.store import connect, utcnow
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


class Clock:
    def __init__(self):
        self.t = utcnow()

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path, config):
    make_repo(config.repos[0].path)
    clock = Clock()
    core = Core(connect(tmp_path / "db.sqlite"), clock=clock)
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    return core, manager, fake, clock


async def test_start_creates_worktree_and_session(env):
    core, manager, fake, _ = env
    task = core.create_task("Fix bug", "app", body="details")
    run = await manager.start_task(task.id)
    assert run is not None
    spec, prompt = fake.started[0]
    assert spec.cwd.exists() and "Fix bug" in prompt and "details" in prompt
    assert spec.auto_allow_commands == ("uv run pytest", "git status")
    run = core.get_run(run.id)
    assert run.status == "running" and run.session_id == f"sess-{run.id}"
    assert core.get_task(task.id).branch == f"sb/{task.id}"


async def test_question_round_trip_and_double_answer(env):
    core, manager, fake, _ = env
    seen = []

    async def listener(kind, data):
        seen.append((kind, data))

    manager.listeners.append(listener)
    run = await manager.start_task(core.create_task("T", "app").id)
    pending = fake.ask(run.id, "decision", {"questions": [{"question": "A or B?"}]})
    await asyncio.sleep(0)
    [q] = core.pending_questions()
    assert seen == [("question", {"question_id": q.id})]
    await manager.answer(q.id, {"answers": {"A or B?": "A"}}, via="web")
    assert await pending == {"answers": {"A or B?": "A"}}
    with pytest.raises(AlreadyAnswered):
        await manager.answer(q.id, {"answers": {"A or B?": "B"}}, via="api")


async def test_no_capacity_queues_then_pump_starts(env):
    core, manager, fake, _ = env
    manager.config.settings.max_concurrent_runs = 1
    first = await manager.start_task(core.create_task("A", "app").id)
    second_task = core.create_task("B", "app")
    assert await manager.start_task(second_task.id) is None
    assert core.get_task(second_task.id).status == "queued"
    await manager.turn_finished(first.id, "done")
    assert core.get_run(first.id).status == "idle"
    assert core.get_task(second_task.id).status == "active"
    assert len(fake.started) == 2


async def test_follow_up_on_idle_run_and_closed_run(env):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    await manager.turn_finished(run.id, "done")
    await manager.send(run.id, "now add tests")
    assert fake.sent[-1] == (run.id, "now add tests", "queue")
    assert core.get_run(run.id).status == "running"
    await manager.stop(run.id)
    assert fake.closed == [run.id]
    with pytest.raises(RunClosed):
        await manager.send(run.id, "more")


async def test_stall_raises_failure_question(env):
    core, manager, _, clock = env
    run = await manager.start_task(core.create_task("T", "app").id)
    clock.t += timedelta(minutes=21)
    assert await manager.check_stalls() == [run.id]
    q = core.pending_question_for(run.id)
    assert q.kind == "failure" and q.body["error_kind"] == "stalled"
    assert core.get_run(run.id).status == "waiting"


async def test_failure_retry_resumes(env):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    await manager.failed(run.id, "crash", "boom")
    q = core.pending_question_for(run.id)
    await manager.answer(q.id, {"action": "retry"}, via="web")
    assert fake.resumed[-1][1].startswith("The previous attempt failed")


async def test_close_task_releases_worktree(env):
    core, manager, fake, _ = env
    task = core.create_task("T", "app")
    run = await manager.start_task(task.id)
    await manager.close_task(task.id, "done")
    assert core.get_task(task.id).status == "done"
    assert core.get_run(run.id).status == "stopped"
    assert fake.closed == [run.id]
    assert not Path(core.get_task(task.id).worktree).exists()


# --- failure-mode coverage beyond the brief --------------------------------


async def test_rate_limit_sets_cooldown_and_auth_marks_unusable(env):
    core, manager, _, _ = env
    a = await manager.start_task(core.create_task("A", "app").id)
    await manager.failed(a.id, "rate_limit", "429")
    acct = core.conn.execute(
        "SELECT cooldown_until FROM accounts WHERE alias = ?", (a.account,)
    ).fetchone()
    assert acct["cooldown_until"] is not None
    b = await manager.start_task(core.create_task("B", "app").id)
    assert b.account != a.account
    await manager.failed(b.id, "auth", "401")
    row = core.conn.execute(
        "SELECT usable FROM accounts WHERE alias = ?", (b.account,)
    ).fetchone()
    assert row["usable"] == 0


async def test_runtime_start_error_becomes_failure_question(env):
    core, manager, fake, _ = env

    async def boom(spec, prompt):
        raise RuntimeError("cannot open")

    fake.start = boom
    run = await manager.start_task(core.create_task("T", "app").id)
    q = core.pending_question_for(run.id)
    assert q.kind == "failure" and "cannot open" in q.body["detail"]
    assert core.get_run(run.id).status == "waiting"


async def test_failed_while_question_pending_cancels_old_question(env):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    ask = fake.ask(run.id, "decision", {"questions": []})
    await asyncio.sleep(0)
    [old] = core.pending_questions()
    await manager.failed(run.id, "crash", "boom")
    assert core.get_question(old.id).status == "cancelled"
    assert core.pending_question_for(run.id).kind == "failure"
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(ask, 1)
    assert manager._waiters == {}


async def test_broken_repo_task_goes_to_draft_and_queue_continues(env):
    core, manager, _, _ = env
    manager.config.settings.max_concurrent_runs = 1
    bad_repo = manager.config.repos[0].model_copy(
        update={"alias": "bad", "path": manager.config.repos[0].path / "nope"}
    )
    manager.config.repos.append(bad_repo)
    seen = []

    async def listener(kind, data):
        seen.append((kind, data))

    manager.listeners.append(listener)
    first = await manager.start_task(core.create_task("A", "app").id)
    bad = core.create_task("Bad", "bad")
    good = core.create_task("Good", "app")
    assert await manager.start_task(bad.id) is None  # no slot: queued
    assert await manager.start_task(good.id) is None
    await manager.turn_finished(first.id, "done")
    assert core.get_task(bad.id).status == "draft"
    assert core.get_task(good.id).status == "active"
    [(_, data)] = [e for e in seen if e[0] == "task_start_failed"]
    assert data["task_id"] == bad.id and data["error"]
    events = core.events_for("task", bad.id)
    assert any(e["kind"] == "task.start_failed" and e["error"] for e in events)
    manager.config.settings.max_concurrent_runs = 5  # direct start propagates
    with pytest.raises(worktrees.WorktreeError):
        await manager.start_task(bad.id)


async def test_late_callbacks_after_stop_do_not_revive_run(env):
    core, manager, _, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    await manager.stop(run.id)
    before = core.events_for("run", run.id)
    await manager.session_started(run.id, "late-session")
    await manager.message(run.id, "late")
    await manager.turn_finished(run.id, "late")
    await manager.failed(run.id, "crash", "late")
    with pytest.raises(RunClosed):
        await manager.question(run.id, "decision", {"questions": []})
    assert core.get_run(run.id).status == "stopped"
    assert core.get_run(run.id).session_id != "late-session"
    assert core.pending_question_for(run.id) is None
    assert core.events_for("run", run.id) == before


async def test_requeue_and_stop_failure_actions(env):
    core, manager, _, _ = env
    manager.config.settings.max_concurrent_runs = 1
    task = core.create_task("T", "app")
    run = await manager.start_task(task.id)
    await manager.failed(run.id, "crash", "boom")
    q = core.pending_question_for(run.id)
    await manager.answer(q.id, {"action": "stop"}, via="web")
    assert core.get_run(run.id).status == "stopped"
    # requeue: old run stopped, task goes back through the queue, new run starts
    task2 = core.create_task("U", "app")
    run2 = await manager.start_task(task2.id)
    await manager.failed(run2.id, "crash", "boom")
    q2 = core.pending_question_for(run2.id)
    await manager.answer(q2.id, {"action": "requeue"}, via="web")
    assert core.get_run(run2.id).status == "stopped"
    assert core.get_task(task2.id).status == "active"
    assert len(core.list_runs(task_id=task2.id)) == 2


async def test_stop_cancels_pending_question_and_waiter(env):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    ask = fake.ask(run.id, "decision", {"questions": []})
    await asyncio.sleep(0)
    [q] = core.pending_questions()
    await manager.stop(run.id)
    assert core.get_question(q.id).status == "cancelled"
    with pytest.raises(asyncio.CancelledError):
        await ask
    assert (await manager.stop(run.id)).status == "stopped"


async def test_answer_without_waiter_resumes_session(env):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    q = core.raise_question(run.id, "decision", {"questions": []})
    await fake.close(run.id)
    await manager.answer(q.id, {"answers": {"x": "y"}}, via="web")
    assert "Before an interruption" in fake.resumed[-1][1]
    assert core.get_run(run.id).status == "running"


async def test_send_without_live_session_resumes(env):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    await manager.turn_finished(run.id, "done")
    await fake.close(run.id)
    await manager.send(run.id, "again")
    assert fake.resumed[-1][1] == "again"


async def test_stall_ignores_recent_and_non_running(env):
    core, manager, _, clock = env
    run = await manager.start_task(core.create_task("T", "app").id)
    clock.t += timedelta(minutes=19)
    assert await manager.check_stalls() == []
    await manager.turn_finished(run.id, "done")
    clock.t += timedelta(minutes=60)
    assert await manager.check_stalls() == []


# --- final review fixes ------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "body", "bad"),
    [
        (
            "failure",
            {
                "error_kind": "crash",
                "detail": "d",
                "actions": ["retry", "requeue", "stop"],
            },
            {},
        ),
        (
            "failure",
            {
                "error_kind": "crash",
                "detail": "d",
                "actions": ["retry", "requeue", "stop"],
            },
            {"action": "bogus"},
        ),
        ("permission", {"tool": "Bash", "input": {}}, {}),
        ("permission", {"tool": "Bash", "input": {}}, {"allow": "yes"}),
        ("approval", {"title": "Ship?"}, {"message": "hm"}),
        ("decision", {"questions": []}, {}),
        ("decision", {"questions": []}, {"answers": "A"}),
    ],
)
async def test_invalid_answer_is_rejected_before_consuming(env, kind, body, bad):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    q = core.raise_question(run.id, kind, body)
    with pytest.raises(ValueError):
        await manager.answer(q.id, bad, via="api")
    assert core.get_question(q.id).status == "pending"
    assert core.get_run(run.id).status == "waiting"
    assert fake.closed == [] and fake.resumed == []


async def _refuse(*args, **kwargs):
    raise ConnectionError("connect refused")


async def test_retry_whose_resume_raises_becomes_new_failure_question(env):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    await manager.failed(run.id, "crash", "boom")
    await fake.close(run.id)
    q = core.pending_question_for(run.id)
    fake.resume = _refuse
    answered = await manager.answer(q.id, {"action": "retry"}, via="web")
    assert answered.status == "answered"
    new = core.pending_question_for(run.id)
    assert new.id != q.id and new.kind == "failure"
    assert "connect refused" in new.body["detail"]
    assert core.get_run(run.id).status == "waiting"


async def test_answer_without_waiter_whose_resume_raises_fails_run(env):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    q = core.raise_question(run.id, "decision", {"questions": []})
    await fake.close(run.id)
    fake.resume = _refuse
    await manager.answer(q.id, {"answers": {}}, via="web")
    assert core.get_question(q.id).status == "answered"
    failure = core.pending_question_for(run.id)
    assert failure.kind == "failure" and "connect refused" in failure.body["detail"]


@pytest.mark.parametrize("live", [True, False])
async def test_send_whose_runtime_raises_fails_run(env, live):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    await manager.turn_finished(run.id, "done")
    if live:
        fake.send = _refuse
    else:
        await fake.close(run.id)
        fake.resume = _refuse
    await manager.send(run.id, "more")
    failure = core.pending_question_for(run.id)
    assert failure.kind == "failure" and "connect refused" in failure.body["detail"]
    kinds = [e["kind"] for e in core.events_for("run", run.id)]
    assert "run.message" in kinds


async def test_retry_without_session_id_restates_the_task(env):
    core, manager, fake, _ = env
    original_start = fake.start
    fake.start = _refuse
    run = await manager.start_task(core.create_task("T", "app", body="details").id)
    fake.start = original_start
    assert core.get_run(run.id).session_id is None
    q = core.pending_question_for(run.id)
    await manager.answer(q.id, {"action": "retry"}, via="web")
    prompt = fake.resumed[-1][1]
    assert prompt.startswith("# Task: T") and "details" in prompt
    assert "The previous attempt failed" in prompt


async def test_send_without_session_id_restates_the_task(env):
    core, manager, fake, _ = env
    fake.start = _refuse
    run = await manager.start_task(core.create_task("T", "app").id)
    await manager.send(run.id, "try again please")
    prompt = fake.resumed[-1][1]
    assert prompt.startswith("# Task: T") and prompt.endswith("try again please")


async def test_task_without_runtime_or_account_is_parked_not_blocking(env):
    core, manager, _, _ = env
    seen = []

    async def listener(kind, data):
        seen.append((kind, data))

    manager.listeners.append(listener)
    codex = core.create_task("Codex", "app", runtime="codex", queued=True)
    good = core.create_task("Good", "app", queued=True)
    started = await manager.pump_queue()
    assert [r.task_id for r in started] == [good.id]
    assert core.get_task(codex.id).status == "draft"
    assert core.get_task(good.id).status == "active"
    events = core.events_for("task", codex.id)
    assert any(
        e["kind"] == "task.start_failed" and "codex" in e["error"] for e in events
    )
    assert [d["task_id"] for k, d in seen if k == "task_start_failed"] == [codex.id]


async def test_capacity_shortage_still_keeps_fifo(env):
    core, manager, _, _ = env
    manager.config.settings.max_concurrent_runs = 1
    await manager.start_task(core.create_task("A", "app").id)
    b = core.create_task("B", "app", queued=True)
    assert await manager.pump_queue() == []
    assert core.get_task(b.id).status == "queued"


async def test_runtime_activity_keeps_run_from_stalling(env):
    core, manager, _, clock = env
    run = await manager.start_task(core.create_task("T", "app").id)
    clock.t += timedelta(minutes=15)
    await manager.activity(run.id)  # e.g. a tool-only turn
    clock.t += timedelta(minutes=15)
    assert await manager.check_stalls() == []
    clock.t += timedelta(minutes=6)
    assert await manager.check_stalls() == [run.id]


async def test_activity_after_stop_is_ignored(env):
    core, manager, _, clock = env
    run = await manager.start_task(core.create_task("T", "app").id)
    await manager.stop(run.id)
    before = core.get_run(run.id).last_activity_at
    clock.t += timedelta(minutes=5)
    await manager.activity(run.id)
    assert core.get_run(run.id).last_activity_at == before


async def test_parallel_questions_on_one_run_are_serialized(env):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    first = fake.ask(run.id, "permission", {"tool": "Bash", "input": {"n": 1}})
    second = fake.ask(run.id, "permission", {"tool": "Bash", "input": {"n": 2}})
    await asyncio.sleep(0.01)
    [q1] = core.pending_questions()
    assert q1.body["input"] == {"n": 1} and not second.done()
    await manager.answer(q1.id, {"allow": True}, via="web")
    assert await asyncio.wait_for(first, 1) == {"allow": True}
    await asyncio.sleep(0.01)
    [q2] = core.pending_questions()
    assert q2.body["input"] == {"n": 2}
    await manager.answer(q2.id, {"allow": False}, via="web")
    assert await asyncio.wait_for(second, 1) == {"allow": False}


@pytest.mark.parametrize("end", ["failed", "stop"])
async def test_queued_question_gives_up_when_run_fails_or_stops(env, end):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    first = fake.ask(run.id, "permission", {"tool": "Bash", "input": {}})
    second = fake.ask(run.id, "permission", {"tool": "Bash", "input": {}})
    await asyncio.sleep(0.01)
    if end == "failed":
        await manager.failed(run.id, "crash", "boom")
    else:
        await manager.stop(run.id)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, 1)
    with pytest.raises(RunClosed):
        await asyncio.wait_for(second, 1)
    pending = core.pending_questions()
    assert [q.kind for q in pending] == (["failure"] if end == "failed" else [])


def _yielding_close(fake):
    """Make close() yield like ClaudeRuntime.close -> client.disconnect()."""
    original = fake.close

    async def close(run_id):
        await asyncio.sleep(0.01)
        await original(run_id)

    fake.close = close


@pytest.mark.parametrize("end", ["stop", "close_task", "failed"])
async def test_queued_question_cannot_slip_in_while_session_closes(env, end):
    core, manager, fake, _ = env
    _yielding_close(fake)
    task = core.create_task("T", "app")
    run = await manager.start_task(task.id)
    first = fake.ask(run.id, "permission", {"tool": "Bash", "input": {"n": 1}})
    second = fake.ask(run.id, "permission", {"tool": "Bash", "input": {"n": 2}})
    await asyncio.sleep(0.01)
    if end == "stop":
        await manager.stop(run.id)
    elif end == "close_task":
        await manager.close_task(task.id, "cancelled")
    else:
        await manager.failed(run.id, "crash", "boom")
    await asyncio.sleep(0.01)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, 1)
    with pytest.raises(RunClosed):
        await asyncio.wait_for(second, 1)
    pending = core.pending_questions()
    if end == "failed":
        assert [q.kind for q in pending] == ["failure"]
    else:
        assert pending == []
        assert core.get_run(run.id).status == "stopped"


async def test_question_arriving_while_stopping_is_refused(env):
    core, manager, fake, _ = env
    _yielding_close(fake)
    run = await manager.start_task(core.create_task("T", "app").id)
    stopping = asyncio.create_task(manager.stop(run.id))
    await asyncio.sleep(0)  # stop() is now inside close()
    late = fake.ask(run.id, "permission", {"tool": "Bash", "input": {}})
    await stopping
    with pytest.raises(RunClosed):
        await asyncio.wait_for(late, 1)
    assert core.pending_questions() == []
    assert core.get_run(run.id).status == "stopped"


@pytest.mark.parametrize(
    ("kind", "answer"),
    [("permission", {"allow": True}), ("failure", {"action": "retry"})],
)
async def test_answering_orphan_on_stopped_run_never_resumes_it(env, kind, answer):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    body = {"tool": "Bash", "input": {}}
    if kind == "failure":
        body = {"error_kind": "crash", "detail": "x", "actions": ["retry", "stop"]}
    orphan = core.raise_question(run.id, kind, body)  # no waiter
    core.set_run_status(run.id, "stopped")
    await manager.close_task(core.get_run(run.id).task_id, "done")
    await manager.answer(orphan.id, answer, via="web")
    assert core.get_run(run.id).status == "stopped"
    assert fake.resumed == [] and fake.sent == []


async def test_spec_carries_the_repo_git_dir(env):
    core, manager, fake, _ = env
    await manager.start_task(core.create_task("T", "app").id)
    spec, _ = fake.started[0]
    assert spec.git_dir == manager.config.repos[0].path / ".git"


async def test_tool_use_is_recorded_as_a_bounded_summary(env):
    core, manager, fake, _ = env
    task = core.create_task("Fix bug", "app")
    run = await manager.start_task(task.id)
    await fake.use_tool(run.id, "Bash", {"command": "TOKEN=abc123456789 make"})
    await fake.use_tool(run.id, "Write", {"file_path": "a.py", "content": "x"})
    tools = [e for e in core.run_events(run.id) if e.kind == "run.tool"]
    assert [e.data for e in tools] == [
        {"tool": "Bash", "summary": "TOKEN=*** make"},
        {"tool": "Write", "summary": "a.py"},
    ]
    await manager.stop(run.id)
    await fake.use_tool(run.id, "Bash", {"command": "late"})  # ignored
    assert [e.kind for e in core.run_events(run.id)][-1] == "run.status"


# --- M3c Task 5: refusal reasons in events ----------------------------------
#
# Failure modes, written before the code:
#  1. the 10 s pump writes a task.no_capacity row per tick (log flood);
#  2. a changed reason set (an account enabled, a cooldown moved) is never
#     recorded because an older identical row exists;
#  3. a task that ran, was requeued and waits again for the same reasons
#     gets no new task.no_capacity row (the old one predates its last run);
#  4. accounts all over the usage limit leave the queue stuck forever;
#  5. a usage-skipped account is not explained in run.account_chosen;
#  6. a full daemon (global slot) is not told apart from "no account".


def _kinds(core, subject_id, kind):
    rows = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_id = ? AND kind = ? ORDER BY id",
        (subject_id, kind),
    ).fetchall()
    return [json.loads(r["data_json"]) for r in rows]


async def test_no_capacity_event_is_written_once_per_reason_set(env):
    core, manager, _, _ = env
    for alias in ("claude-a", "claude-b"):
        st.set_disabled(core, alias, True)
    task = core.create_task("A", "app")
    for _ in range(3):
        assert await manager.start_task(task.id) is None
        await manager.pump_queue()
    [row] = _kinds(core, task.id, "task.no_capacity")
    assert row == {
        "provider": "claude",
        "global_slot": True,
        "reasons": [
            {"alias": "claude-a", "reason": "disabled by operator"},
            {"alias": "claude-b", "reason": "disabled by operator"},
        ],
    }
    st.set_disabled(core, "claude-a", False)
    capacity.set_cooldown(core, "claude-a", core.clock() + timedelta(minutes=5))
    await manager.pump_queue()
    await manager.pump_queue()
    assert len(_kinds(core, task.id, "task.no_capacity")) == 2  # reasons changed
    st.set_disabled(core, "claude-b", False)
    [run] = await manager.pump_queue()
    assert run.account == "claude-b"
    [chosen] = _kinds(core, run.id, "run.account_chosen")
    assert chosen["account"] == "claude-b"
    assert [r["alias"] for r in chosen["refused"]] == ["claude-a"]
    assert chosen["over_limit"] == []


async def test_a_requeued_task_records_its_wait_again(env):
    core, manager, _, _ = env
    st.set_disabled(core, "claude-a", True)
    st.set_disabled(core, "claude-b", True)
    task = core.create_task("A", "app")
    assert await manager.start_task(task.id) is None
    st.set_disabled(core, "claude-b", False)
    run = await manager.start_task(task.id)
    await manager.stop(run.id)
    st.set_disabled(core, "claude-b", True)
    assert await manager.start_task(task.id) is None
    rows = _kinds(core, task.id, "task.no_capacity")
    assert len(rows) == 2 and rows[0] == rows[1]


async def test_a_full_daemon_is_recorded_as_the_global_slot(env):
    core, manager, _, _ = env
    manager.config.settings.max_concurrent_runs = 1
    await manager.start_task(core.create_task("A", "app").id)
    second = core.create_task("B", "app")
    assert await manager.start_task(second.id) is None
    await manager.pump_queue()
    [row] = _kinds(core, second.id, "task.no_capacity")
    assert row["global_slot"] is False
    assert row["reasons"] == [{"alias": "claude-a", "reason": "busy 1/1"}]


async def test_accounts_all_over_the_usage_limit_still_start_the_queue(env):
    core, manager, _, _ = env
    manager.config.settings.usage_skip_percent = 80
    for alias, pct in (("claude-a", 85), ("claude-b", 99)):
        st.record_usage(
            core,
            alias,
            [st.UsageWindow("weekly", pct, core.clock() + timedelta(days=1))],
        )
    task = core.create_task("A", "app", queued=True)
    [run] = await manager.pump_queue()
    assert run.task_id == task.id and run.account == "claude-a"
    assert _kinds(core, task.id, "task.no_capacity") == []
    [chosen] = _kinds(core, run.id, "run.account_chosen")
    assert chosen["refused"] == []
    assert chosen["over_limit"] == [
        {"alias": "claude-a", "reason": "weekly usage 85% (limit 80%)"},
        {"alias": "claude-b", "reason": "weekly usage 99% (limit 80%)"},
    ]
    # the next start passes the busy hot account for the other hot one
    run2 = await manager.start_task(core.create_task("B", "app").id)
    assert run2.account == "claude-b"


# --- M3c Task 5 fixes (review findings) -------------------------------------
#
# Failure modes, written before the code:
#  1. the dedupe lookup of the task's last run.account_chosen walks every
#     run event (782 ms per tick with 1M events, on the event loop);
#  2. the faster lookup misses a run event and a requeued task's wait is
#     not recorded again (covered by test_a_requeued_task_records_its_wait_again);
#  3. a stored used_percent of "93" crashes selection and stops pump_queue;
#  4. a long cooldown that crosses UTC midnight changes its reason text and
#     writes one extra task.no_capacity row per day.


def test_last_start_lookup_searches_the_events_subject_index(env):
    core, *_ = env
    plan = core.conn.execute(
        "EXPLAIN QUERY PLAN " + runs_mod._LAST_START_SQL, ("task_x", 0)
    ).fetchall()
    details = [r["detail"] for r in plan]
    on_events = [d for d in details if "events" in d]
    assert on_events, details
    # both columns, plus the id range since the last wait
    want = "SEARCH events USING INDEX events_subject (subject_type=? AND subject_id=?"
    assert all(d.startswith(want) and "id>?" in d for d in on_events), details
    assert not any(d.startswith("SCAN events") for d in details), details


async def test_last_start_lookup_finds_only_this_tasks_runs(env):
    core, manager, _, _ = env
    other = await manager.start_task(core.create_task("other", "app").id)
    task = core.create_task("A", "app")
    sql = runs_mod._LAST_START_SQL

    def last_start(after=0):
        return core.conn.execute(sql, (task.id, after)).fetchone()["id"]

    assert last_start() is None
    run = await manager.start_task(task.id)
    [chosen] = core.conn.execute(
        "SELECT id FROM events WHERE subject_id = ? AND kind = 'run.account_chosen'",
        (run.id,),
    ).fetchall()
    core.record_event("run", run.id, "run.status", status="x")  # not a start
    core.record_event("run", other.id, "run.account_chosen", account="claude-a")
    assert last_start() == last_start(chosen["id"] - 1) == chosen["id"]
    assert last_start(chosen["id"]) is None  # no start since that event


async def test_a_string_used_percent_does_not_stop_the_pump(env):
    core, manager, _, _ = env
    core.conn.execute(
        "UPDATE accounts SET usage_json = ?, usage_at = ? WHERE alias = 'claude-a'",
        ('[{"kind": "weekly", "used_percent": "93", "resets_at": null}]', core.now()),
    )
    task = core.create_task("A", "app", queued=True)
    [run] = await manager.pump_queue()
    assert run.task_id == task.id and run.account == "claude-a"


async def test_a_cooldown_across_utc_midnight_writes_no_extra_event(env):
    core, manager, _, clock = env
    clock.t = datetime(2026, 10, 4, 23, 50, tzinfo=UTC)
    for alias in ("claude-a", "claude-b"):
        st.set_typed_cooldown(
            core, alias, clock.t + timedelta(days=3), "weekly", "weekly limit"
        )
    task = core.create_task("A", "app")
    assert await manager.start_task(task.id) is None
    await manager.pump_queue()
    clock.t += timedelta(minutes=20)  # 00:10 the next day
    await manager.pump_queue()
    clock.t = datetime(2026, 10, 7, 0, 10, tzinfo=UTC)  # the cooldown ends today
    await manager.pump_queue()
    [row] = _kinds(core, task.id, "task.no_capacity")
    assert row["reasons"][0]["reason"] == "weekly cooldown until 2026-10-07 23:50Z"
