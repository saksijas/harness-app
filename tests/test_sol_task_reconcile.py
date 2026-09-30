"""INFRA-303 (operator correction "duplicate role replacement") --
reconcile a project to exactly one visible Sol task, and retire an
unreferenced duplicate."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import (
    MERGER_MODEL,
    MERGER_PROVIDER,
    CodexMerger,
)
from hermes_orchestrator.codex_rpc import CodexRequestFailed
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.sol_task_reconcile import (
    ADOPT_PRIOR_SOL_TASK_REASON,
    RetireDuplicateSolTask,
    SolTaskReconcile,
    SolTaskReconcileRefused,
)
from tests.test_codex_merger import PROMPT_PATH, FakeRpc, _merger_for, _project_config
from tests.test_project_teams import bind_ready, seed_channel

NOW = datetime(2026, 9, 10, 20, 5, tzinfo=UTC)
NOW_ISO = NOW.isoformat()


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def rpc() -> FakeRpc:
    return FakeRpc()


class RecordingSeatPackageBinder:
    """A minimal :class:`~hermes_orchestrator.codex_merger.
    SeatPackageBinderPort` fake that only records every call -- no real
    ``role_packages``/``seat_packages`` plumbing needed to prove
    ``configure_adopted_thread`` binds the seat at the CORRECT (post-
    replacement) generation."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str, str]] = []

    def bind_seat(
        self, seat_id: str, generation: int, project_key: str, role: str
    ) -> Any:
        self.calls.append((seat_id, generation, project_key, role))
        return None


def _seed_historical_wake(
    database: Database, *, project_key: str, thread_id: str, generation: int
) -> None:
    """The minimal durable binding that makes a thread historically
    referenced: one live ``wake_deliveries`` row naming it."""

    stamp = NOW_ISO
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, attempts, created_at, updated_at"
            ") VALUES (?, 'ev-wake', 'admitted', 'issue-1', "
            f"'{'a' * 40}', '{'b' * 40}', 'feature/x', "
            "'/repo/demo/manifest.json', 'digest-1', 1, 1, 1, 1, 0, "
            "'delivered', ?, ?, 0, ?, ?)",
            (project_key, thread_id, generation, stamp, stamp),
        )


def _events(database: Database) -> list[Any]:
    return EventStore(database).list_after(0)


# -- SolTaskReconcile ----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key", ["agent-orchestration", "pr2"])
async def test_reconcile_adopts_the_readable_prior_task(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    """The exact incident: a fresh, history-free duplicate is the live
    channel; the authoritative, still-readable ``Reviewer:`` task is
    adopted in its place -- the channel row, the team, and the
    now-unreferenced duplicate are all reconciled in one call."""

    binder = RecordingSeatPackageBinder()
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={project_key: _project_config(project_key)},
        prompt_file=PROMPT_PATH,
        now=lambda: NOW,
        package_binder=binder,
    )
    teams = ProjectTeamService(database, now=lambda: NOW)
    duplicate = "thr_dup"
    prior = "thr_prior"
    team = bind_ready(
        teams,
        database,
        project_key,
        cell_id="cell-1",
        thread_id=duplicate,
        sol_generation=1,
    )

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": duplicate, "name": f"Merger: {project_key}"},
                    {"id": prior, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    report = await reconcile.run(project_key)

    assert report.outcome == "adopted"
    assert report.adopted_thread_id == prior
    assert report.current_thread_id == prior
    assert report.current_generation == 2
    assert report.retired_thread_id == duplicate
    assert report.retirement_outcome == "retired"

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.thread_id == prior
    assert channel.generation == 2
    assert channel.state == "ready"
    assert channel.prior_thread_id == duplicate
    assert channel.replacement_reason == "adopt_prior_sol_task"
    assert channel.contract_version is None
    assert channel.model == MERGER_MODEL
    assert channel.provider == MERGER_PROVIDER

    live = teams.live_team(project_key)
    assert live is not None
    assert live.sol_thread_id == prior
    assert live.sol_generation == 2
    assert live.generation == team.generation + 1
    assert live.fable_cell_id == team.fable_cell_id
    assert live.fable_session_id == team.fable_session_id
    assert live.state == "ready"

    old_row = database.execute(
        "SELECT state FROM project_teams WHERE project_key = ? AND generation = ?",
        (project_key, team.generation),
    ).fetchone()
    assert old_row is not None
    assert old_row["state"] == "superseded"

    assert rpc.archived_thread_ids == [duplicate]
    assert rpc.methods.count("thread/archive") == 1
    assert rpc.methods.count("thread/start") == 0

    # The seat is bound at the NEW (post-replacement) generation, not 1.
    assert binder.calls
    assert all(
        generation == 2
        for seat_id, generation, _project, _role in binder.calls
        if seat_id == prior
    )

    retirement_row = database.execute(
        "SELECT * FROM sol_task_retirements WHERE thread_id = ?", (duplicate,)
    ).fetchone()
    assert retirement_row is not None
    assert retirement_row["project_key"] == project_key
    assert retirement_row["reason"] == "bootstrap_duplicate_unreferenced"
    assert retirement_row["current_thread_id"] == prior
    assert retirement_row["current_generation"] == 2

    event_types = [record.event_type for record in _events(database)]
    assert event_types.count("reviewer_task_reconcile.completed") == 1
    assert event_types.count("reviewer_task.retired") == 1


@pytest.mark.asyncio
async def test_reconcile_prefers_the_reviewer_named_candidate(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    duplicate = "thr_dup"
    bootstrap_two = "thr_bootstrap_two"
    prior = "thr_prior"
    bind_ready(teams, database, project_key, thread_id=duplicate, sol_generation=1)

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": duplicate, "name": f"Merger: {project_key}"},
                    {"id": bootstrap_two, "name": f"Merger: {project_key}"},
                    {"id": prior, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    report = await reconcile.run(project_key)

    assert report.outcome == "adopted"
    assert report.adopted_thread_id == prior


@pytest.mark.asyncio
async def test_reconcile_reports_already_authoritative_when_current_has_history(
    database: Database, rpc: FakeRpc
) -> None:
    """A current channel that already carries real history (a wake) is
    authoritative -- never replaced, and the still-readable candidates
    are simply left alone."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    current = "thr_current"
    other = "thr_other"
    team = bind_ready(teams, database, project_key, thread_id=current, sol_generation=1)
    _seed_historical_wake(
        database, project_key=project_key, thread_id=current, generation=1
    )

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": current, "name": f"Reviewer: {project_key}"},
                    {"id": other, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    report = await reconcile.run(project_key)

    assert report.outcome == "already_authoritative"
    assert report.current_thread_id == current
    assert report.current_generation == 1
    assert report.other_candidates == (other,)
    assert report.retired_thread_id is None

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.thread_id == current
    assert channel.generation == 1
    live = teams.live_team(project_key)
    assert live is not None
    assert live.generation == team.generation
    assert rpc.archived_thread_ids == []
    assert database.scalar("SELECT COUNT(*) FROM sol_task_retirements") == 0

    event_types = [record.event_type for record in _events(database)]
    assert event_types == ["reviewer_task_reconcile.completed"]


@pytest.mark.asyncio
async def test_reconcile_reports_nothing_to_adopt_when_no_other_candidates(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    current = "thr_current"
    bind_ready(teams, database, project_key, thread_id=current, sol_generation=1)

    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": current, "name": f"Reviewer: {project_key}"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    report = await reconcile.run(project_key)

    assert report.outcome == "nothing_to_adopt"
    assert rpc.archived_thread_ids == []
    assert database.scalar("SELECT COUNT(*) FROM sol_task_retirements") == 0
    event_types = [record.event_type for record in _events(database)]
    assert event_types == ["reviewer_task_reconcile.completed"]


@pytest.mark.asyncio
async def test_reconcile_refuses_two_irreducible_reviewer_candidates(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    current = "thr_current"
    bind_ready(teams, database, project_key, thread_id=current, sol_generation=1)

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": current, "name": f"Merger: {project_key}"},
                    {"id": "thr_one", "name": f"Reviewer: {project_key}"},
                    {"id": "thr_two", "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await reconcile.run(project_key)
    assert excinfo.value.reason == "prior_task_ambiguous"

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.thread_id == current
    assert channel.generation == 1
    assert teams.live_team(project_key).sol_thread_id == current  # type: ignore[union-attr]
    assert rpc.archived_thread_ids == []
    event_types = [record.event_type for record in _events(database)]
    assert event_types == ["reviewer_task_reconcile.refused"]


@pytest.mark.asyncio
async def test_reconcile_refuses_when_no_channel_exists(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await reconcile.run(project_key)
    assert excinfo.value.reason == "channel_not_ready"
    assert rpc.methods == []


@pytest.mark.asyncio
async def test_reconcile_refuses_when_team_is_uncertain(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    current = "thr_current"
    team = bind_ready(teams, database, project_key, thread_id=current, sol_generation=1)
    teams.mark_uncertain(
        project_key, expected_generation=team.generation, reason="test uncertainty"
    )

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await reconcile.run(project_key)
    assert excinfo.value.reason == "team_uncertain"
    assert rpc.methods == []


@pytest.mark.asyncio
async def test_reconcile_resumes_a_crashed_replacing_channel(
    database: Database, rpc: FakeRpc
) -> None:
    """A run that stops right after ``begin_replacement`` (an RPC
    failure on the exact prior-thread re-proof, right before commit)
    leaves the channel durably ``replacing``. A second call resumes at
    exactly that step -- exactly one archive, one new team generation."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    duplicate = "thr_dup"
    prior = "thr_prior"
    team = bind_ready(
        teams, database, project_key, thread_id=duplicate, sol_generation=1
    )

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": duplicate, "name": f"Merger: {project_key}"},
                    {"id": prior, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    prior_reads = {"n": 0}

    async def fail_second_prior_read(method: str) -> None:
        if method != "thread/read":
            return
        _, params = rpc.requests[-1]
        if (params or {}).get("threadId") != prior:
            return
        prior_reads["n"] += 1
        if prior_reads["n"] == 2:
            raise CodexRequestFailed("thread/read", -32603, "transport error")

    rpc.on_request = fail_second_prior_read

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    with pytest.raises(CodexRequestFailed):
        await reconcile.run(project_key)

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.state == "replacing"
    assert channel.thread_id == duplicate
    assert channel.generation == 1
    assert channel.replacement_reason == "adopt_prior_sol_task"
    assert rpc.archived_thread_ids == []
    assert teams.live_team(project_key).generation == team.generation  # type: ignore[union-attr]

    rpc.on_request = None
    report = await reconcile.run(project_key)

    assert report.outcome == "adopted"
    assert report.current_thread_id == prior
    assert report.retired_thread_id == duplicate
    assert rpc.methods.count("thread/archive") == 1
    assert rpc.archived_thread_ids == [duplicate]

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.state == "ready"
    assert channel.thread_id == prior
    assert channel.generation == 2

    live = teams.live_team(project_key)
    assert live is not None
    assert live.generation == team.generation + 1
    assert live.sol_thread_id == prior


# -- RetireDuplicateSolTask ------------------------------------------------


@pytest.mark.asyncio
async def test_retire_archives_and_records_an_audit_row(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    seed_channel(
        database,
        project_key=project_key,
        thread_id="thr_current",
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW_ISO,
    )
    duplicate = "thr_dup"
    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": duplicate, "name": f"Merger: {project_key}"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    retire = RetireDuplicateSolTask(
        database, EventStore(database), merger, now=lambda: NOW, ids=lambda: "ret-1"
    )
    report = await retire.run(project_key, thread_id=duplicate)

    assert report.outcome == "retired"
    assert report.retirement_id == "ret-1"
    assert report.task_name == f"Merger: {project_key}"
    assert rpc.archived_thread_ids == [duplicate]
    assert rpc.methods.count("thread/archive") == 1

    row = database.execute(
        "SELECT * FROM sol_task_retirements WHERE thread_id = ?", (duplicate,)
    ).fetchone()
    assert row is not None
    assert row["retirement_id"] == "ret-1"
    assert row["project_key"] == project_key
    assert row["task_name"] == f"Merger: {project_key}"
    assert row["reason"] == "bootstrap_duplicate_unreferenced"
    assert row["current_thread_id"] == "thr_current"
    assert row["current_generation"] == 1

    event_types = [record.event_type for record in _events(database)]
    assert event_types == ["reviewer_task.retired"]


@pytest.mark.asyncio
async def test_retire_refuses_the_current_channel_thread(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    seed_channel(
        database,
        project_key=project_key,
        thread_id="thr_current",
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW_ISO,
    )

    retire = RetireDuplicateSolTask(
        database, EventStore(database), merger, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await retire.run(project_key, thread_id="thr_current")
    assert excinfo.value.reason == "task_is_current"
    assert rpc.methods == []
    assert database.scalar("SELECT COUNT(*) FROM sol_task_retirements") == 0
    event_types = [record.event_type for record in _events(database)]
    assert event_types == ["reviewer_task.retire_refused"]


@pytest.mark.asyncio
async def test_retire_refuses_a_thread_bound_to_a_live_team(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    duplicate = "thr_dup"
    bind_ready(teams, database, project_key, thread_id=duplicate, sol_generation=1)
    # The current channel row is repointed at a DIFFERENT thread, leaving
    # `duplicate` still bound as the live project team's Sol member.
    seed_channel(
        database,
        project_key=project_key,
        thread_id="thr_current",
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW_ISO,
    )
    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": duplicate, "name": f"Reviewer: {project_key}"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    retire = RetireDuplicateSolTask(
        database, EventStore(database), merger, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await retire.run(project_key, thread_id=duplicate)
    assert excinfo.value.reason == "task_bound_to_team"
    assert rpc.archived_thread_ids == []


@pytest.mark.asyncio
async def test_retire_refuses_a_thread_not_denoting_this_project(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    seed_channel(
        database,
        project_key=project_key,
        thread_id="thr_current",
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW_ISO,
    )
    foreign = "thr_foreign"
    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": foreign, "name": "Reviewer: some-other-project"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    retire = RetireDuplicateSolTask(
        database, EventStore(database), merger, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await retire.run(project_key, thread_id=foreign)
    assert excinfo.value.reason == "task_not_sol_role"
    assert rpc.archived_thread_ids == []


@pytest.mark.asyncio
async def test_retire_refuses_an_unreadable_thread(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    seed_channel(
        database,
        project_key=project_key,
        thread_id="thr_current",
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW_ISO,
    )
    rpc.set_thread_list(archived=False, pages=[{"data": []}])
    rpc.set_thread_list(archived=True, pages=[{"data": []}])
    rpc.fail(
        "thread/read", CodexRequestFailed("thread/read", -32603, "transport error")
    )

    retire = RetireDuplicateSolTask(
        database, EventStore(database), merger, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await retire.run(project_key, thread_id="thr_ghost")
    assert excinfo.value.reason == "task_unreadable"
    assert rpc.archived_thread_ids == []


@pytest.mark.asyncio
async def test_retire_refuses_a_historically_referenced_thread(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    seed_channel(
        database,
        project_key=project_key,
        thread_id="thr_current",
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW_ISO,
    )
    duplicate = "thr_dup"
    _seed_historical_wake(
        database, project_key=project_key, thread_id=duplicate, generation=1
    )
    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": duplicate, "name": f"Merger: {project_key}"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    retire = RetireDuplicateSolTask(
        database, EventStore(database), merger, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await retire.run(project_key, thread_id=duplicate)
    assert excinfo.value.reason == "task_referenced"
    assert "wake_deliveries" in excinfo.value.detail
    assert rpc.archived_thread_ids == []


@pytest.mark.asyncio
async def test_retire_is_idempotent_for_an_already_archived_duplicate(
    database: Database, rpc: FakeRpc
) -> None:
    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    seed_channel(
        database,
        project_key=project_key,
        thread_id="thr_current",
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW_ISO,
    )
    duplicate = "thr_dup"
    rpc.set_thread_list(archived=False, pages=[{"data": []}])
    rpc.set_thread_list(
        archived=True,
        pages=[{"data": [{"id": duplicate, "name": f"Merger: {project_key}"}]}],
    )

    retire = RetireDuplicateSolTask(
        database, EventStore(database), merger, now=lambda: NOW
    )
    report = await retire.run(project_key, thread_id=duplicate)

    assert report.outcome == "already_retired"
    assert report.retirement_id is None
    assert rpc.archived_thread_ids == []
    assert rpc.methods.count("thread/archive") == 0
    assert database.scalar("SELECT COUNT(*) FROM sol_task_retirements") == 0
    assert _events(database) == []


# -- Sol correction 32d4c11f: C09 / C10 / C13 / C15 / C16 -----------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary", ["replaced", "configured", "team_rebound", "before_retirement"]
)
async def test_reconcile_converges_after_a_crash_at_every_post_commit_boundary(
    database: Database, rpc: FakeRpc, boundary: str
) -> None:
    """C09: a crash injected right after EACH durable post-commit
    boundary -- replacement commit, configuration, team rebinding, and
    immediately before retirement ever runs -- still converges to the
    SAME target and generation on retry, with exactly one new team
    generation and exactly one archive across both attempts."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    duplicate = "thr_dup"
    prior = "thr_prior"
    team = bind_ready(
        teams, database, project_key, thread_id=duplicate, sol_generation=1
    )

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": duplicate, "name": f"Merger: {project_key}"},
                    {"id": prior, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    fired = {"n": 0}

    if boundary == "before_retirement":
        real_retire_run = reconcile._retire.run

        async def flaky_retire(*args: object, **kwargs: object) -> object:
            if fired["n"] == 0:
                fired["n"] += 1
                raise RuntimeError("injected crash before retirement")
            return await real_retire_run(*args, **kwargs)  # type: ignore[arg-type]

        reconcile._retire.run = flaky_retire  # type: ignore[method-assign]
    else:
        real_advance = reconcile._advance_phase

        def flaky_advance(operation_id: str, phase: str) -> str:
            if phase == boundary and fired["n"] == 0:
                fired["n"] += 1
                raise RuntimeError(f"injected crash after {boundary}")
            return real_advance(operation_id, phase)

        reconcile._advance_phase = flaky_advance  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await reconcile.run(project_key)

    if boundary == "before_retirement":
        reconcile._retire.run = real_retire_run  # type: ignore[method-assign]
    else:
        reconcile._advance_phase = real_advance  # type: ignore[method-assign]

    report = await reconcile.run(project_key)

    assert report.outcome == "adopted"
    assert report.current_thread_id == prior
    assert report.current_generation == 2
    assert report.retired_thread_id == duplicate
    assert report.retirement_outcome == "retired"

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.thread_id == prior
    assert channel.generation == 2
    assert channel.state == "ready"

    live = teams.live_team(project_key)
    assert live is not None
    assert live.generation == team.generation + 1
    assert live.sol_thread_id == prior
    assert live.sol_generation == 2

    assert rpc.methods.count("thread/archive") == 1
    assert rpc.archived_thread_ids == [duplicate]

    operation_row = database.execute(
        "SELECT phase, target_thread_id FROM sol_task_reconciliations "
        "WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    assert operation_row is not None
    assert operation_row["phase"] == "completed"
    assert operation_row["target_thread_id"] == prior


@pytest.mark.asyncio
async def test_reconcile_is_idempotent_across_two_runs_before_any_wake(
    database: Database, rpc: FakeRpc
) -> None:
    """C10: a rerun before the newly-adopted thread has ANY wake history
    must not resurrect the explicitly-retired duplicate. The channel's
    own completed-adoption marker (``replacement_reason`` +
    ``prior_thread_id``) is recognized as authoritative WITHOUT
    discovery, so the retired duplicate is never even reconsidered."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    duplicate = "thr_dup"
    prior = "thr_prior"
    team = bind_ready(
        teams, database, project_key, thread_id=duplicate, sol_generation=1
    )

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": duplicate, "name": f"Merger: {project_key}"},
                    {"id": prior, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    first = await reconcile.run(project_key)
    assert first.outcome == "adopted"
    assert first.current_thread_id == prior
    assert first.current_generation == 2

    thread_list_calls_before = rpc.methods.count("thread/list")
    archive_calls_before = rpc.methods.count("thread/archive")

    second = await reconcile.run(project_key)

    assert second.outcome == "already_authoritative"
    assert second.current_thread_id == prior
    assert second.current_generation == 2
    assert second.retired_thread_id is None

    # No re-discovery, and certainly no second archive/adoption.
    assert rpc.methods.count("thread/list") == thread_list_calls_before
    assert rpc.methods.count("thread/archive") == archive_calls_before == 1
    assert rpc.archived_thread_ids == [duplicate]

    live = teams.live_team(project_key)
    assert live is not None
    assert live.generation == team.generation + 1
    assert live.sol_thread_id == prior

    retirement_row = database.execute(
        "SELECT state FROM sol_task_retirements WHERE thread_id = ?", (duplicate,)
    ).fetchone()
    assert retirement_row is not None
    assert retirement_row["state"] == "finalized"
    assert database.scalar("SELECT COUNT(*) FROM sol_task_retirements") == 1

    event_types = [record.event_type for record in _events(database)]
    assert event_types.count("reviewer_task_reconcile.completed") == 2
    assert event_types.count("reviewer_task.retired") == 1


@pytest.mark.asyncio
async def test_retire_refuses_when_current_identity_changes_mid_flight(
    database: Database, rpc: FakeRpc
) -> None:
    """C13: a concurrent replacement can install the exact thread being
    retired as the project's new current identity WHILE retirement's own
    discovery await is in flight, before team rebinding ever runs. The
    mutation-fence re-check (task_is_current), re-read atomically with
    the retirement-intent insert immediately before the archive is ever
    dispatched, catches this -- no archive ever runs."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    duplicate = "thr_dup"
    target = "thr_target"
    seed_channel(
        database,
        project_key=project_key,
        thread_id=duplicate,
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW_ISO,
    )
    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": target, "name": f"Merger: {project_key}"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    real_discover = merger.discover_existing_sol_tasks

    async def race_during_discovery(pk: str) -> object:
        # Simulate a concurrent reconcile that has completed the
        # replacement (installing `target` as current) but has NOT YET
        # rebound the project team -- exactly the window C13 closes.
        merger.begin_replacement(
            pk,
            expected_thread_id=duplicate,
            expected_generation=1,
            reason=ADOPT_PRIOR_SOL_TASK_REASON,
        )
        merger.complete_replacement(
            pk,
            expected_thread_id=duplicate,
            expected_generation=1,
            new_thread_id=target,
        )
        return await real_discover(pk)

    merger.discover_existing_sol_tasks = race_during_discovery  # type: ignore[method-assign]

    retire = RetireDuplicateSolTask(
        database, EventStore(database), merger, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await retire.run(project_key, thread_id=target)
    assert excinfo.value.reason == "task_is_current"
    assert rpc.archived_thread_ids == []
    assert rpc.methods.count("thread/archive") == 0

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.thread_id == target
    assert channel.generation == 2

    assert database.scalar("SELECT COUNT(*) FROM sol_task_retirements") == 0
    event_types = [record.event_type for record in _events(database)]
    assert event_types == ["reviewer_task.retire_refused"]


@pytest.mark.asyncio
async def test_reconcile_authority_spans_every_generation(
    database: Database, rpc: FakeRpc
) -> None:
    """C15: a current task adopted to generation 2 whose only history
    sits at generation 1 remains authoritative -- current-task authority
    is assessed across EVERY generation the thread has ever run under,
    never only the current one."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    current = "thr_current"
    other = "thr_other"
    team = bind_ready(teams, database, project_key, thread_id=current, sol_generation=1)
    _seed_historical_wake(
        database, project_key=project_key, thread_id=current, generation=1
    )
    # The channel is now at generation 2 under the SAME thread id -- as
    # if adopted a second time -- while the wake stays recorded at
    # generation 1.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET generation = 2 WHERE project_key = ?",
            (project_key,),
        )

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": current, "name": f"Reviewer: {project_key}"},
                    {"id": other, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    report = await reconcile.run(project_key)

    assert report.outcome == "already_authoritative"
    assert report.current_thread_id == current
    assert report.current_generation == 2
    assert rpc.archived_thread_ids == []

    live = teams.live_team(project_key)
    assert live is not None
    assert live.generation == team.generation
    assert database.scalar("SELECT COUNT(*) FROM sol_task_retirements") == 0


@pytest.mark.asyncio
async def test_retire_replays_a_single_receipt_when_the_audit_step_fails_after_archive(
    database: Database, rpc: FakeRpc
) -> None:
    """C16: the external archive succeeds, then the audit
    (finalize+event) transaction fails. Replay must record exactly one
    retirement receipt/event total and must NEVER issue a second
    archive."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    seed_channel(
        database,
        project_key=project_key,
        thread_id="thr_current",
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW_ISO,
    )
    duplicate = "thr_dup"
    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": duplicate, "name": f"Merger: {project_key}"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    events = EventStore(database)
    real_append = events.append
    fired = {"n": 0}

    def flaky_append(connection: Any, event: Any) -> Any:
        if event.event_type == "reviewer_task.retired" and fired["n"] == 0:
            fired["n"] += 1
            raise RuntimeError("injected crash in the audit transaction")
        return real_append(connection, event)

    events.append = flaky_append  # type: ignore[method-assign]

    retire = RetireDuplicateSolTask(
        database, events, merger, now=lambda: NOW, ids=lambda: "ret-1"
    )
    with pytest.raises(RuntimeError):
        await retire.run(project_key, thread_id=duplicate)

    assert rpc.archived_thread_ids == [duplicate]
    assert rpc.methods.count("thread/archive") == 1

    row = database.execute(
        "SELECT state, archived_at FROM sol_task_retirements WHERE thread_id = ?",
        (duplicate,),
    ).fetchone()
    assert row is not None
    assert row["state"] == "archived"
    assert row["archived_at"] is not None
    assert _events(database) == []

    report = await retire.run(project_key, thread_id=duplicate)

    assert report.outcome == "retired"
    assert report.retirement_id == "ret-1"

    # Exactly one archive across BOTH attempts.
    assert rpc.archived_thread_ids == [duplicate]
    assert rpc.methods.count("thread/archive") == 1

    row = database.execute(
        "SELECT state FROM sol_task_retirements WHERE thread_id = ?", (duplicate,)
    ).fetchone()
    assert row is not None
    assert row["state"] == "finalized"

    event_types = [record.event_type for record in _events(database)]
    assert event_types == ["reviewer_task.retired"]


# -- Sol correction 0bbc3600: C04 / C06 -----------------------------------


@pytest.mark.asyncio
async def test_reconcile_recovers_uncertain_channel_after_transient_config_failure(
    database: Database, rpc: FakeRpc
) -> None:
    """C04: a crash after the replacement commit, then a transient
    configuration-read failure, marks the channel `uncertain` at the
    exact recorded target. A later retry, once the provider recovers,
    must re-prove that SAME target through `configure_adopted_thread(
    ..., recover_uncertain=True)` rather than ever re-discovering,
    reversing the replacement, or inflating the generation -- and a
    transient failure must journal `reviewer_task_reconcile.retry_pending`
    and leave the operation retryable at its recorded phase."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    duplicate = "thr_dup"
    prior = "thr_prior"
    team = bind_ready(
        teams, database, project_key, thread_id=duplicate, sol_generation=1
    )

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": duplicate, "name": f"Merger: {project_key}"},
                    {"id": prior, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    prior_reads = {"n": 0}

    async def fail_third_prior_read(method: str) -> None:
        if method != "thread/read":
            return
        _, params = rpc.requests[-1]
        if (params or {}).get("threadId") != prior:
            return
        prior_reads["n"] += 1
        # 1st: discover_readable_sol_candidates' readability proof.
        # 2nd: the pre-commit re-proof right before complete_replacement.
        # 3rd: configure_adopted_thread's own persisted-thread load --
        # the one this test fails, AFTER the replacement has committed.
        if prior_reads["n"] == 3:
            raise CodexRequestFailed("thread/read", -32603, "transport error")

    rpc.on_request = fail_third_prior_read

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    with pytest.raises(Exception):  # noqa: B017 -- exact type owned by codex_merger
        await reconcile.run(project_key)

    rpc.on_request = None

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.thread_id == prior
    assert channel.generation == 2
    assert channel.state == "uncertain"

    operation_row = database.execute(
        "SELECT phase, target_thread_id FROM sol_task_reconciliations "
        "WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    assert operation_row is not None
    assert operation_row["phase"] == "replaced"
    assert operation_row["target_thread_id"] == prior

    event_types = [record.event_type for record in _events(database)]
    assert "reviewer_task_reconcile.retry_pending" in event_types

    live = teams.live_team(project_key)
    assert live is not None
    assert live.generation == team.generation  # never rebound yet
    assert rpc.methods.count("thread/archive") == 0

    report = await reconcile.run(project_key)

    assert report.outcome == "adopted"
    assert report.current_thread_id == prior
    assert report.current_generation == 2
    assert report.retired_thread_id == duplicate
    assert report.retirement_outcome == "retired"

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.state == "ready"
    assert channel.thread_id == prior
    assert channel.generation == 2  # never inflated

    live = teams.live_team(project_key)
    assert live is not None
    assert live.generation == team.generation + 1
    assert live.sol_thread_id == prior
    assert live.sol_generation == 2

    assert rpc.methods.count("thread/archive") == 1
    assert rpc.archived_thread_ids == [duplicate]

    operation_row = database.execute(
        "SELECT phase FROM sol_task_reconciliations WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    assert operation_row is not None
    assert operation_row["phase"] == "completed"


@pytest.mark.asyncio
async def test_reconcile_claim_refuses_a_target_reserved_for_retirement(
    database: Database, rpc: FakeRpc
) -> None:
    """C06 (ordering 2): a retirement intent reserved for a candidate
    target immediately AFTER ``_claim_fresh``'s own retired-thread-ids
    snapshot read (but before the claim transaction) must make
    reconciliation fail closed -- the target is never published as
    current, and no operation row is left behind.

    Both discovery (C10, ``codex_merger``) and ``_claim_fresh`` itself
    already exclude any thread with an EXISTING ``sol_task_retirements``
    row from candidacy, so the reservation here is inserted as a side
    effect of ``_retired_thread_ids`` itself -- returning its OWN
    genuinely-stale (not-yet-reserved) result first, exactly like an
    independent retirement committing its intent transaction in the
    narrow window between that snapshot read and the claim transaction
    a moment later."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    current = "thr_current"
    prior = "thr_prior"
    bind_ready(teams, database, project_key, thread_id=current, sol_generation=1)

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    real_retired_ids = reconcile._retired_thread_ids

    def reserve_after_retired_ids_check(pk: str) -> frozenset[str]:
        result = real_retired_ids(pk)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO sol_task_retirements("
                "retirement_id, project_key, thread_id, task_name, "
                "reason, current_thread_id, current_generation, "
                "references_json, archived_at, recorded_at, state, "
                "intended_at"
                ") VALUES (?, ?, ?, ?, 'bootstrap_duplicate_unreferenced', "
                "?, ?, '{}', NULL, ?, 'intended', ?)",
                (
                    "ret-reserved",
                    pk,
                    prior,
                    f"Reviewer: {pk}",
                    current,
                    1,
                    NOW_ISO,
                    NOW_ISO,
                ),
            )
        return result

    reconcile._retired_thread_ids = reserve_after_retired_ids_check  # type: ignore[method-assign]

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": current, "name": f"Merger: {project_key}"},
                    {"id": prior, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await reconcile.run(project_key)
    assert excinfo.value.reason == "target_reserved_for_retirement"

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.thread_id == current
    assert channel.generation == 1
    assert channel.state == "ready"

    assert (
        database.scalar(
            "SELECT COUNT(*) FROM sol_task_reconciliations WHERE project_key = ?",
            (project_key,),
        )
        == 0
    )
    assert rpc.methods.count("thread/archive") == 0
    live = teams.live_team(project_key)
    assert live is not None
    assert live.sol_thread_id == current
    event_types = [record.event_type for record in _events(database)]
    assert event_types == ["reviewer_task_reconcile.refused"]


@pytest.mark.asyncio
async def test_retire_refuses_a_target_a_concurrent_reconcile_already_claimed(
    database: Database, rpc: FakeRpc
) -> None:
    """C06 (ordering 1): pause retirement's discovery, let a concurrent
    `SolTaskReconcile.run` claim (and, mid-flight, crash on) the exact
    thread being retired as ITS target -- retirement's intent
    transaction must re-check open-reconciliation ownership for that
    exact thread INSIDE ITSELF and refuse; no archive of the claimed
    target ever runs."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    duplicate = "thr_dup"
    prior = "thr_prior"
    bind_ready(teams, database, project_key, thread_id=duplicate, sol_generation=1)

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": duplicate, "name": f"Merger: {project_key}"},
                    {"id": prior, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    real_discover = merger.discover_existing_sol_tasks
    fired = {"n": 0}
    prior_reads = {"n": 0}

    async def fail_second_prior_read(method: str) -> None:
        if method != "thread/read":
            return
        _, params = rpc.requests[-1]
        if (params or {}).get("threadId") != prior:
            return
        prior_reads["n"] += 1
        if prior_reads["n"] == 2:
            raise CodexRequestFailed("thread/read", -32603, "transport error")

    async def race_during_discovery(pk: str) -> object:
        if fired["n"] == 0:
            fired["n"] += 1
            # A concurrent reconcile claims `prior` as its target, then
            # crashes right before its own commit -- the claim row is
            # left open (phase 'claimed', target_thread_id == prior).
            rpc.on_request = fail_second_prior_read
            with pytest.raises(CodexRequestFailed):
                await reconcile.run(pk)
            rpc.on_request = None
        return await real_discover(pk)

    merger.discover_existing_sol_tasks = race_during_discovery  # type: ignore[method-assign]

    retire = RetireDuplicateSolTask(
        database, EventStore(database), merger, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await retire.run(project_key, thread_id=prior)
    assert excinfo.value.reason == "reconcile_in_progress"

    assert rpc.archived_thread_ids == []
    assert rpc.methods.count("thread/archive") == 0
    assert database.scalar("SELECT COUNT(*) FROM sol_task_retirements") == 0

    operation_row = database.execute(
        "SELECT phase, target_thread_id FROM sol_task_reconciliations "
        "WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    assert operation_row is not None
    assert operation_row["phase"] == "claimed"
    assert operation_row["target_thread_id"] == prior


# -- Sol correction 13d6e8dd: C03 / C04 -----------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing_method", ["thread/name/set", "thread/section/move", "thread/goal/set"]
)
async def test_reconcile_retries_each_configuration_effect_individually(
    database: Database, rpc: FakeRpc, failing_method: str
) -> None:
    """C03: ``configure_adopted_thread`` now runs naming/pinning/goal
    BEFORE the CAS that publishes ``ready`` -- a failure in any ONE of
    them, injected right after ``complete_replacement`` commits the
    channel to ``configuring`` at the target, must leave the channel
    non-ready (never ``ready``-but-unconfigured) and the operation
    retryable at ``replaced``. Retrying must actually complete the SAME
    required effect (never silently skip it) before team rebinding or
    retirement ever run, and neither the channel nor the team
    generation is ever inflated across the two attempts."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    duplicate = "thr_dup"
    prior = "thr_prior"
    team = bind_ready(
        teams, database, project_key, thread_id=duplicate, sol_generation=1
    )

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": duplicate, "name": f"Merger: {project_key}"},
                    {"id": prior, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])
    rpc.fail(
        failing_method,
        CodexRequestFailed(failing_method, -32603, "transport error"),
    )

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    with pytest.raises(CodexRequestFailed):
        await reconcile.run(project_key)

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.thread_id == prior
    assert channel.generation == 2
    assert channel.state == "configuring"
    assert channel.configured_at is None

    operation_row = database.execute(
        "SELECT phase, target_thread_id FROM sol_task_reconciliations "
        "WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    assert operation_row is not None
    assert operation_row["phase"] == "replaced"
    assert operation_row["target_thread_id"] == prior

    live = teams.live_team(project_key)
    assert live is not None
    assert live.generation == team.generation  # never rebound yet
    assert rpc.methods.count("thread/archive") == 0

    failing_calls_before_retry = rpc.methods.count(failing_method)
    rpc.clear_failures()

    report = await reconcile.run(project_key)

    assert report.outcome == "adopted"
    assert report.current_thread_id == prior
    assert report.current_generation == 2  # never inflated
    assert report.retired_thread_id == duplicate
    assert report.retirement_outcome == "retired"
    # The previously-failing effect actually ran again and completed --
    # never silently skipped.
    assert rpc.methods.count(failing_method) == failing_calls_before_retry + 1

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.state == "ready"
    assert channel.thread_id == prior
    assert channel.generation == 2  # never inflated
    assert channel.configured_at is not None

    live = teams.live_team(project_key)
    assert live is not None
    assert live.generation == team.generation + 1
    assert live.sol_thread_id == prior
    assert live.sol_generation == 2

    assert rpc.methods.count("thread/archive") == 1
    assert rpc.archived_thread_ids == [duplicate]


@pytest.mark.asyncio
async def test_reconcile_crash_after_configuration_never_reconfigures_or_inflates(
    database: Database, rpc: FakeRpc
) -> None:
    """C03: once ``configure_adopted_thread``'s single CAS has committed
    (``ready`` with ``configured_at`` set -- readiness and configuration
    completion are now the SAME atomic moment), a crash before this
    operation records phase ``configured`` must never cause a retry to
    re-run naming/pinning/goal again, and must never inflate the
    channel or team generation -- the ``ready``-with-``configured_at``
    shortcut recognizes the channel as genuinely done and advances
    straight past it."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    duplicate = "thr_dup"
    prior = "thr_prior"
    team = bind_ready(
        teams, database, project_key, thread_id=duplicate, sol_generation=1
    )

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": duplicate, "name": f"Merger: {project_key}"},
                    {"id": prior, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    real_advance = reconcile._advance_phase
    fired = {"n": 0}

    def flaky_advance(operation_id: str, phase: str) -> str:
        if phase == "configured" and fired["n"] == 0:
            fired["n"] += 1
            raise RuntimeError("injected crash right after configuration")
        return real_advance(operation_id, phase)

    reconcile._advance_phase = flaky_advance  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await reconcile.run(project_key)

    reconcile._advance_phase = real_advance  # type: ignore[method-assign]

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.thread_id == prior
    assert channel.generation == 2
    assert channel.state == "ready"
    assert channel.configured_at is not None

    operation_row = database.execute(
        "SELECT phase FROM sol_task_reconciliations WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    assert operation_row is not None
    assert operation_row["phase"] == "replaced"  # never advanced to configured

    calls_before_retry = {
        method: rpc.methods.count(method)
        for method in ("thread/name/set", "thread/section/move", "thread/goal/set")
    }

    report = await reconcile.run(project_key)

    assert report.outcome == "adopted"
    assert report.current_thread_id == prior
    assert report.current_generation == 2  # never inflated

    # The ready-with-configured_at shortcut recognized the channel as
    # already configured and never re-ran any of these idempotent
    # effects a second time.
    for method, calls in calls_before_retry.items():
        assert rpc.methods.count(method) == calls

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.generation == 2  # never inflated

    live = teams.live_team(project_key)
    assert live is not None
    assert live.generation == team.generation + 1
    assert live.sol_thread_id == prior
    assert live.sol_generation == 2

    assert rpc.methods.count("thread/archive") == 1
    assert rpc.archived_thread_ids == [duplicate]


@pytest.mark.asyncio
async def test_retire_replay_refuses_when_thread_becomes_current_during_discovery_await(
    database: Database, rpc: FakeRpc
) -> None:
    """C04: a crash after retirement intent was recorded but before the
    external archive ran (``state = 'intended'``) leaves this thread
    eligible for replay. If a competing adoption publishes this EXACT
    thread as the channel's new CURRENT identity while replay's own
    ``discover_existing_sol_tasks`` await is in flight, replay must
    re-validate that before ever re-issuing the archive -- never archive
    a thread that became current through a competing claim. The
    superseded retirement is closed out as ``superseded`` (never
    ``finalized``, which means an archive actually happened) without ever
    journaling ``reviewer_task.retired``."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    other = "thr_other"
    target = "thr_target"
    seed_channel(
        database,
        project_key=project_key,
        thread_id=other,
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW_ISO,
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO sol_task_retirements("
            "retirement_id, project_key, thread_id, task_name, reason, "
            "current_thread_id, current_generation, references_json, "
            "archived_at, recorded_at, state, intended_at"
            ") VALUES ('ret-1', ?, ?, 'Reviewer: demo', "
            "'bootstrap_duplicate_unreferenced', ?, 1, '{}', NULL, ?, "
            "'intended', ?)",
            (project_key, target, other, NOW_ISO, NOW_ISO),
        )
    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": target, "name": f"Reviewer: {project_key}"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    real_discover = merger.discover_existing_sol_tasks

    async def race_during_discovery(pk: str) -> object:
        # A competing adoption completes and publishes `target` (the
        # thread THIS retirement is about to re-archive) as the
        # channel's new current identity, entirely during replay's own
        # discovery await -- the exact race window C04 closes.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE reviewer_channels SET thread_id = ?, "
                "generation = generation + 1, state = 'ready', "
                "configured_at = ?, updated_at = ? WHERE project_key = ?",
                (target, NOW_ISO, NOW_ISO, pk),
            )
        return await real_discover(pk)

    merger.discover_existing_sol_tasks = race_during_discovery  # type: ignore[method-assign]

    retire = RetireDuplicateSolTask(
        database, EventStore(database), merger, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await retire.run(project_key, thread_id=target)
    assert excinfo.value.reason == "task_is_current"

    assert rpc.archived_thread_ids == []
    assert rpc.methods.count("thread/archive") == 0

    row = database.execute(
        "SELECT state FROM sol_task_retirements WHERE retirement_id = 'ret-1'"
    ).fetchone()
    assert row is not None
    assert row["state"] == "superseded"

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.thread_id == target

    event_types = [record.event_type for record in _events(database)]
    assert event_types == ["reviewer_task.retire_refused"]
    assert "reviewer_task.retired" not in event_types


@pytest.mark.asyncio
async def test_retire_replay_refuses_when_target_claimed_by_open_reconciliation(
    database: Database, rpc: FakeRpc
) -> None:
    """C04 (second claim ordering): the competing claim this time is an
    OPEN reconciliation naming ``target`` (still ``phase='claimed'``,
    never yet published) rather than an already-current channel --
    replay must refuse ``reconcile_in_progress`` and still never
    archive."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    other = "thr_other"
    target = "thr_target"
    seed_channel(
        database,
        project_key=project_key,
        thread_id=other,
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW_ISO,
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO sol_task_retirements("
            "retirement_id, project_key, thread_id, task_name, reason, "
            "current_thread_id, current_generation, references_json, "
            "archived_at, recorded_at, state, intended_at"
            ") VALUES ('ret-1', ?, ?, 'Reviewer: demo', "
            "'bootstrap_duplicate_unreferenced', ?, 1, '{}', NULL, ?, "
            "'intended', ?)",
            (project_key, target, other, NOW_ISO, NOW_ISO),
        )
    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": target, "name": f"Reviewer: {project_key}"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    real_discover = merger.discover_existing_sol_tasks

    async def race_during_discovery(pk: str) -> object:
        # An independent reconciliation claims `target` as ITS own
        # target during replay's own discovery await -- never published
        # (still 'claimed'), but already an atomic exclusion.
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO sol_task_reconciliations("
                "operation_id, project_key, current_thread_id, "
                "current_generation, target_thread_id, phase, reason, "
                "created_at, updated_at"
                ") VALUES ('op-race', ?, ?, 1, ?, 'claimed', "
                "'adopt_prior_sol_task', ?, ?)",
                (pk, other, target, NOW_ISO, NOW_ISO),
            )
        return await real_discover(pk)

    merger.discover_existing_sol_tasks = race_during_discovery  # type: ignore[method-assign]

    retire = RetireDuplicateSolTask(
        database, EventStore(database), merger, now=lambda: NOW
    )
    with pytest.raises(SolTaskReconcileRefused) as excinfo:
        await retire.run(project_key, thread_id=target)
    assert excinfo.value.reason == "reconcile_in_progress"

    assert rpc.archived_thread_ids == []
    assert rpc.methods.count("thread/archive") == 0

    row = database.execute(
        "SELECT state FROM sol_task_retirements WHERE retirement_id = 'ret-1'"
    ).fetchone()
    assert row is not None
    assert row["state"] == "superseded"

    event_types = [record.event_type for record in _events(database)]
    assert event_types == ["reviewer_task.retire_refused"]
    assert "reviewer_task.retired" not in event_types
