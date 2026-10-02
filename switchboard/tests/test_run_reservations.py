import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from switchboard.config import Config
from switchboard.core import capacity, worktrees
from switchboard.core.runs import RunManager, WorkspaceBusy
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.fake import FakeRuntime
from tests.test_recovery import boot
from tests.test_worktrees import make_repo


class GatedRuntime(FakeRuntime):
    """start() parks on a gate, so concurrent starts interleave for real."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def start(self, spec, prompt) -> None:
        await self.gate.wait()
        await super().start(spec, prompt)


@pytest.fixture
def gated(tmp_path: Path, config: Config) -> SimpleNamespace:
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "g.db"))
    capacity.sync_accounts(core, config.accounts)
    runtime = GatedRuntime()
    manager = RunManager(core, config, {"claude": runtime})
    runtime.callbacks = manager
    return SimpleNamespace(core=core, manager=manager, runtime=runtime, config=config)


@pytest.mark.parametrize("pump_first", [True, False])
async def test_competing_starts_make_exactly_one_run(gated, pump_first: bool) -> None:
    core, manager, runtime = gated.core, gated.manager, gated.runtime
    task = core.create_task("T", "app", queued=True)
    starts = [asyncio.create_task(manager.start_task(task.id)) for _ in range(2)]
    pump = asyncio.create_task(manager.pump_queue())
    jobs = [pump, *starts] if pump_first else [*starts, pump]
    await asyncio.sleep(0.05)  # everyone has reached the gate or been refused
    runtime.gate.set()
    results = await asyncio.gather(*jobs, return_exceptions=True)
    assert [
        r
        for r in results
        if isinstance(r, Exception) and not isinstance(r, WorkspaceBusy)
    ] == []
    assert len(core.list_runs(task_id=task.id)) == 1
    assert len(runtime.started) == 1
    assert len(list(gated.config.settings.worktree_root.iterdir())) == 1
    assert core.held_reservation(task.id) is not None


async def test_second_start_while_run_is_live_is_refused(harness) -> None:
    task = harness.core.create_task("T", "app")
    run = await harness.manager.start_task(task.id)
    with pytest.raises(WorkspaceBusy) as info:
        await harness.manager.start_task(task.id)
    assert info.value.holder_run == run.id
    assert len(harness.core.list_runs(task_id=task.id)) == 1


async def test_no_capacity_leaves_no_claim_and_queues(harness, config) -> None:
    config.settings.max_concurrent_runs = 1
    await harness.manager.start_task(harness.core.create_task("A", "app").id)
    second = harness.core.create_task("B", "app")
    assert await harness.manager.start_task(second.id) is None
    assert harness.core.held_reservation(second.id) is None
    assert harness.core.get_task(second.id).status == "queued"


async def test_worktree_failure_leaves_no_claim(harness, monkeypatch) -> None:
    def boom(*a, **k):
        raise worktrees.WorktreeError("no disk")

    monkeypatch.setattr(worktrees, "ensure_worktree", boom)
    task = harness.core.create_task("T", "app")
    with pytest.raises(worktrees.WorktreeError):
        await harness.manager.start_task(task.id)
    assert harness.core.held_reservation(task.id) is None
    assert harness.core.list_runs(task_id=task.id) == []


async def test_runtime_start_failure_keeps_claim_until_stop(harness) -> None:
    async def boom(spec, prompt):
        raise RuntimeError("cannot open session")

    harness.fake.start = boom
    task = harness.core.create_task("T", "app")
    run = await harness.manager.start_task(task.id)
    # failed() parks the run as "waiting" on its failure question
    assert run is not None and run.status == "waiting"
    assert harness.core.pending_question_for(run.id).body["error_kind"] == "crash"
    assert harness.core.held_reservation(task.id) is not None  # retryable
    with pytest.raises(WorkspaceBusy):
        await harness.manager.start_task(task.id)
    await harness.manager.stop(run.id)
    assert harness.core.held_reservation(task.id) is None


async def test_stopped_run_frees_the_task_for_a_new_run(harness) -> None:
    task = harness.core.create_task("T", "app")
    first = await harness.manager.start_task(task.id)
    await harness.manager.stop(first.id)
    second = await harness.manager.start_task(task.id)
    assert second is not None and second.id != first.id


async def test_pump_does_not_spin_on_a_held_but_queued_task(harness) -> None:
    task = harness.core.create_task("T", "app", queued=True)
    harness.core.claim_workspace(task.id, holder="start")  # in-flight elsewhere
    started = await asyncio.wait_for(harness.manager.pump_queue(), timeout=2)
    assert started == []
    assert harness.core.get_task(task.id).status == "queued"


async def test_resume_with_a_lost_claim_fails_the_run_not_a_second_writer(
    harness,
) -> None:
    task = harness.core.create_task("T", "app")
    run = await harness.manager.start_task(task.id)
    harness.core.set_run_status(run.id, "idle")
    await harness.fake.close(run.id)  # session gone: send must reopen it
    other = harness.core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    harness.core.conn.execute(  # a different run now holds the workspace
        "UPDATE reservations SET run_id = ? WHERE task_id = ?", (other.id, task.id)
    )
    await harness.manager.send(run.id, "carry on")
    assert harness.core.pending_question_for(run.id).body["error_kind"] == "crash"
    assert harness.fake.resumed == []
    [q] = harness.core.pending_questions()
    assert "workspace busy" in q.body["detail"]


async def test_restart_between_claim_and_run_releases_and_pump_restarts(
    tmp_path: Path, config: Config
) -> None:
    make_repo(config.repos[0].path)
    db = tmp_path / "db.sqlite"
    core, _, _ = boot(db, config)
    task = core.create_task("T", "app", queued=True)
    core.claim_workspace(task.id, holder="start")  # daemon died right here
    core2, manager2, fake2 = boot(db, config)
    await manager2.recover()
    assert core2.held_reservation(task.id) is None
    [run] = await manager2.pump_queue()
    assert run.task_id == task.id and len(fake2.started) == 1


async def test_restart_mid_start_run_without_session_fails_and_keeps_claim(
    tmp_path: Path, config: Config
) -> None:
    make_repo(config.repos[0].path)
    db = tmp_path / "db.sqlite"
    core, _, _ = boot(db, config)
    task = core.create_task("T", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    core.claim_workspace(task.id, holder="start", run_id=run.id)
    core2, manager2, _ = boot(db, config)
    await manager2.recover()
    assert core2.pending_question_for(run.id).body["error_kind"] == "crash"
    assert core2.held_reservation(task.id) is not None
    with pytest.raises(WorkspaceBusy):
        await manager2.start_task(task.id)  # operator must retry/stop first
    await manager2.stop(run.id)
    assert core2.held_reservation(task.id) is None


async def test_recovery_reconciles_a_run_that_ended_without_release(
    tmp_path: Path, config: Config
) -> None:
    make_repo(config.repos[0].path)
    db = tmp_path / "db.sqlite"
    core, manager, _ = boot(db, config)
    task = core.create_task("T", "app")
    run = await manager.start_task(task.id)
    core.conn.execute("UPDATE runs SET status='stopped' WHERE id=?", (run.id,))
    core2, manager2, _ = boot(db, config)
    await manager2.recover()
    assert core2.held_reservation(task.id) is None


async def test_orchestrator_start_run_reports_a_busy_workspace(harness) -> None:
    tools = OrchestratorTools(harness.manager, lambda text: asyncio.sleep(0))
    task = harness.core.create_task("T", "app")
    harness.core.claim_workspace(task.id, holder="start")
    result = await tools._start(task.id)
    assert result["is_error"] is True
    assert "already has a run in progress" in result["content"][0]["text"]


# M7 (final review): a runtime that is not registered must be a clean
# RuntimeUnavailable, raised before any claim, worktree or run row exists, not
# a KeyError from `self.runtimes[...]` after the run was created.
async def test_start_with_an_unregistered_runtime_is_refused_cleanly(
    harness,
) -> None:
    from switchboard.core.runs import RuntimeUnavailable

    task = harness.core.create_task("X", "app", runtime="codex")
    with pytest.raises(RuntimeUnavailable, match="not available"):
        await harness.manager.start_task(task.id)
    with pytest.raises(RuntimeUnavailable, match="'nope' is not available"):
        await harness.manager.start_task(task.id, runtime="nope")
    assert harness.core.held_reservation(task.id) is None
    assert harness.core.list_runs(task_id=task.id) == []
    assert harness.core.get_task(task.id).worktree is None
