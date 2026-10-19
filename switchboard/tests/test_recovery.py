import asyncio

import pytest

from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


@pytest.fixture
def db_path(tmp_path, config):
    make_repo(config.repos[0].path)
    return tmp_path / "db.sqlite"


def boot(db_path, config):
    core = Core(connect(db_path))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    return core, manager, fake


async def test_waiting_run_resumes_when_answered_after_restart(db_path, config):
    core, manager, fake = boot(db_path, config)
    run = await manager.start_task(core.create_task("T", "app").id)
    fake.ask(run.id, "decision", {"questions": [{"question": "A or B?"}]})
    await asyncio.sleep(0)
    [q] = core.pending_questions()

    core2, manager2, fake2 = boot(db_path, config)  # simulated restart
    await manager2.recover()
    assert fake2.resumed == []  # waiting run not resumed yet
    await manager2.answer(q.id, {"answers": {"A or B?": "B"}}, via="web")
    spec, prompt = fake2.resumed[0]
    assert spec.session_id == f"sess-{run.id}"
    assert "A or B?" in prompt and "'B'" in prompt
    assert core2.get_run(run.id).status == "running"


async def test_running_run_resumed_on_boot(db_path, config):
    core, manager, _ = boot(db_path, config)
    await manager.start_task(core.create_task("T", "app").id)
    _, manager2, fake2 = boot(db_path, config)
    await manager2.recover()
    assert fake2.resumed[0][1].startswith("The daemon restarted")


async def test_run_without_session_restarts_on_boot(db_path, config):
    config.settings.auto_retry_crash = True  # Pair Task 14
    # Pair Task 14: a run the daemon stopped before its session started has
    # nothing to resume: it is restarted as a new run (its first crash),
    # with no question.
    core, _, _ = boot(db_path, config)
    task = core.create_task("T", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/wt", "b")
    core2, manager2, fake2 = boot(db_path, config)
    await manager2.recover()
    assert core2.get_run(run.id).status == "stopped"
    assert core2.pending_question_for(run.id) is None
    [(spec, _)] = fake2.started
    assert spec.run_id != run.id and fake2.resumed == []
    assert core2.get_run(spec.run_id).status == "running"
    kinds = [e["kind"] for e in core2.events_for("task", task.id)]
    assert kinds.count("crash.first") == 1


async def test_idle_and_finished_runs_untouched_on_boot(db_path, config):
    core, manager, _ = boot(db_path, config)
    idle = await manager.start_task(core.create_task("I", "app").id)
    await manager.turn_finished(idle.id, "done for now")
    stopped = await manager.start_task(core.create_task("S", "app").id)
    await manager.stop(stopped.id)
    core2, manager2, fake2 = boot(db_path, config)
    await manager2.recover()
    assert fake2.resumed == []
    assert core2.get_run(idle.id).status == "idle"
    assert core2.get_run(stopped.id).status == "stopped"


async def test_one_failing_resume_does_not_strand_other_runs(db_path, config):
    config.settings.auto_retry_crash = True  # Pair Task 14
    core, manager, _ = boot(db_path, config)
    a = await manager.start_task(core.create_task("A", "app").id)
    b = await manager.start_task(core.create_task("B", "app").id)
    core2, manager2, fake2 = boot(db_path, config)
    original = fake2.resume

    async def flaky(spec, prompt):
        if spec.run_id == a.id:
            raise RuntimeError("cannot reopen")
        await original(spec, prompt)

    fake2.resume = flaky
    await manager2.recover()
    assert [spec.run_id for spec, _ in fake2.resumed] == [b.id]
    # Pair Task 14: the failed resume is retried once by itself; the second
    # failure asks.
    q = core2.pending_question_for(a.id)
    assert q.kind == "failure"
    assert q.body["detail"] == "automatic retry failed: cannot reopen"


async def test_run_with_unknown_account_becomes_failure_question(db_path, config):
    core, _, _ = boot(db_path, config)
    task = core.create_task("T", "app")
    run = core.create_run(task.id, "claude", "build", "removed-acct", "/wt", "b")
    core.set_session(run.id, "sess-x")
    core2, manager2, fake2 = boot(db_path, config)
    await manager2.recover()  # must not raise
    assert fake2.resumed == []
    q = core2.pending_question_for(run.id)
    assert q.kind == "failure" and "removed-acct" in q.body["detail"]
