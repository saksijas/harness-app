"""INFRA-515: a Builder replacement driven through its REAL owners.

``cli._drive_profile_worker_rollouts`` -- the daemon's maintenance step
-- runs over a migrated temp database seeded with INFRA-355's fixture
(schema-shaped rows; alpha's Builder session is made a UUID, as a real
cell's is). The owners are the production classes, not fakes:
``ProjectCellService.request_rotation`` (-> ``request_checkpoint`` ->
the ``handoff_requests`` row) and ``LeadRotation.rotate`` (its
precondition gate and the host-wide ``rotation_queue``). Only their
external edges are test doubles, exactly as ``test_lead_rotation``
builds them: the runner, Linear, the cmux seater and the worktree probe.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator import cli
from hermes_orchestrator.cells import ProjectCellService
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.config import Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.handoffs import HandoffDocument, HandoffService, HandoffTest
from hermes_orchestrator.instance_profiles import parse_worker_tokens
from hermes_orchestrator.lead_rotation import LeadRotation, RotationReport
from hermes_orchestrator.profiles import ProfileHealth, ProfilePool, ProfileRegistry
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.system_winddown import (
    complete_resume,
    request_resume,
    request_wind_down,
)
from tests.remote.test_profile_rollout import (
    ALPHA_CELL,
    BETA_CELL,
    SECRET_PROFILE_ALIAS,
    _seed,
    _settings,
)
from tests.remote.test_profile_rollout_apply import (
    _binder,
    _package,
    _profiles,
)
from tests.test_lead_rotation import (
    NOW,
    RecordingLinear,
    RecordingRunner,
    RecordingSeater,
    make_rotation,
    make_worktree_state,
)
from tests.test_supervisor import FakeService

ALPHA_SESSION = "0b7e2f10-0000-4000-8000-000000000004"
ALPHA_BUILDER = f"alpha|implementer|{ALPHA_CELL}|4"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    opened = Database.open(tmp_path / "state.db")
    _seed(opened)
    with opened.transaction() as connection:
        # A real cell's session is a UUID, shared by the cell, its active
        # worker binding and its lead surface.
        connection.execute(
            "UPDATE project_cells SET session_id = ? WHERE cell_id = ?",
            (ALPHA_SESSION, ALPHA_CELL),
        )
        connection.execute(
            "UPDATE worker_bindings SET session_id = ? WHERE cell_id = ? "
            "AND state = 'active'",
            (ALPHA_SESSION, ALPHA_CELL),
        )
        connection.execute(
            "UPDATE cmux_surface_bindings SET session_id = ? WHERE cell_id = ? "
            "AND state = 'active'",
            (ALPHA_SESSION, ALPHA_CELL),
        )
    try:
        yield opened
    finally:
        opened.close()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return _settings(tmp_path).model_copy(update={"projects": {"alpha": object()}})


class Owners:
    """The production owners over ``database``, composed the way
    ``test_lead_rotation`` composes them, with every ``rotate`` counted."""

    def __init__(self, database: Database, root: Path, *, dirty: bool = False):
        registry_path = root / "profiles.yaml"
        registry_path.write_text(
            "profiles:\n"
            f"  - alias: {SECRET_PROFILE_ALIAS}\n"
            f"    config_dir: {root / '.claude-a'}\n",
            encoding="utf-8",
        )
        registry = ProfileRegistry.load(registry_path)
        pool = ProfilePool(registry, now=lambda: NOW)
        self.pool = pool
        for profile in registry.profiles:
            pool.record_health(
                ProfileHealth(
                    profile_alias=profile.alias,
                    eligible=True,
                    reason="eligible",
                    last_checked_at=NOW,
                )
            )
        runner = RecordingRunner()
        runner.database = database
        self.handoffs = HandoffService(database)
        self.cells = ProjectCellService(
            database=database,
            events=EventStore(database),
            queue=QueueService(database, EventStore(database), {"alpha", "beta"}),
            profiles=pool,
            runner=runner,
            linear=RecordingLinear(),
            project_paths={"alpha": root, "beta": root},
            handoffs=self.handoffs,
        )
        self.bindings = CmuxSurfaceBindings(
            database=database, events=EventStore(database)
        )
        self.seater = RecordingSeater(self.bindings, database)
        self.rotation = make_rotation(
            database,
            self.handoffs,
            self.cells,
            self.bindings,
            self.seater,
            worktree=make_worktree_state(dirty=dirty),
        )
        self.reports: list[RotationReport] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        owners = self

        class Counted:
            async def rotate(self, cell_id: str) -> RotationReport:
                report = await LeadRotation.rotate(owners.rotation, cell_id)
                owners.reports.append(report)
                return report

        monkeypatch.setattr(
            cli,
            "_open_rotation_collaborators",
            lambda settings, runtime: (self.cells, self.seater),
        )
        monkeypatch.setattr(
            cli, "_compose_lead_rotation", lambda *args, **kwargs: Counted()
        )

    def submit_checkpoint(self) -> str:
        document = HandoffDocument(
            cell_id=ALPHA_CELL,
            objective="Finish the alpha issue",
            status="ready to rotate",
            decisions=["replace for a profile rollout"],
            branch="feature/infra-197",
            commits=["deadbeef"],
            pull_request="https://example.invalid/pr/1",
            modified_files=["src/alpha.py"],
            tests=[HandoffTest(command="pytest", outcome="passed")],
            blockers=[],
            remaining_steps=["seat the replacement"],
            commands=["pytest"],
            environment_notes=["none"],
            risks=[],
            next_action="continue the issue",
        )
        return self.handoffs.submit(document).handoff_id


def _runtime(database: Database) -> Any:
    return SimpleNamespace(database=database, cmux_seater=None, profile_pool=None)


def _apply(database: Database, root: Path, key: str) -> int:
    [rollout] = (
        _profiles(database, root)
        .apply_workers(
            document={"implementer": {"model": "sonnet"}},
            workers=parse_worker_tokens(ALPHA_BUILDER),
            idempotency_key=key,
            requested_by="operator-test",
        )
        .rollouts
    )
    assert rollout.target is not None
    assert rollout.target.session_id == ALPHA_SESSION
    return rollout.rollout_id


def _drive(settings: Settings, database: Database) -> list[tuple[str, Any]]:
    steps = asyncio.run(
        cli._drive_profile_worker_rollouts(settings, _runtime(database))
    )
    return [(step.status, step.code) for step in steps]  # type: ignore[attr-defined]


def _row(database: Database, rollout_id: int) -> tuple[Any, ...]:
    row = database.execute(
        "SELECT state, failure_reason, owner_note FROM profile_rollouts "
        "WHERE rollout_id = ?",
        (rollout_id,),
    ).fetchone()
    return tuple(row)


def test_a_queued_rotation_is_left_to_the_daemon_continuation(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owners = Owners(database, tmp_path)
    owners.install(monkeypatch)
    rollout_id = _apply(database, tmp_path, "real-1")
    # Another project's rotation holds the host-wide FIFO's head.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue(cell_id, handoff_id) VALUES (?, ?)",
            (BETA_CELL, "handoff-beta"),
        )

    # Tick 1: the real request_rotation files the checkpoint bound to the
    # targeted session; no handoff answers it yet, so no rotation.
    assert _drive(settings, database) == [("replacing", "awaiting_checkpoint")]
    request = database.execute(
        "SELECT reason, state FROM handoff_requests WHERE cell_id = ?", (ALPHA_CELL,)
    ).fetchone()
    assert tuple(request) == ("profile_rollout", "requested")
    assert (
        database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = ?", (ALPHA_CELL,)
        )
        == "handoff_required"
    )
    assert owners.reports == []

    # Tick 2: the incumbent's handoff answers the request; ONE real
    # rotate runs and queues behind beta.
    owners.submit_checkpoint()
    assert _drive(settings, database) == [("replacing", "rotation_queued")]
    [report] = owners.reports
    assert (report.ok, report.phase) == (False, "queued")
    assert _row(database, rollout_id) == ("pending", None, "rotation_queued")
    queue = database.execute(
        "SELECT cell_id FROM rotation_queue ORDER BY position"
    ).fetchall()
    assert [str(row[0]) for row in queue] == [BETA_CELL, ALPHA_CELL]

    # Tick 3 and on: the queued rotation belongs to the daemon's own
    # continuation (paced by CAPACITY_RETRY_SECONDS); the profile driver
    # never calls rotate a second time.
    for _ in range(3):
        assert _drive(settings, database) == [("replacing", "rotation_queued")]
    assert len(owners.reports) == 1
    assert owners.seater.calls == []
    assert _row(database, rollout_id) == ("pending", None, "rotation_queued")


def test_a_blocked_rotation_is_recorded_failed_with_its_reason(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owners = Owners(database, tmp_path, dirty=True)
    owners.install(monkeypatch)
    rollout_id = _apply(database, tmp_path, "real-2")

    assert _drive(settings, database) == [("replacing", "awaiting_checkpoint")]
    owners.submit_checkpoint()
    assert _drive(settings, database) == [("failed", "rotation_blocked_precondition")]
    [report] = owners.reports
    assert (report.ok, report.phase) == (False, "precondition")
    state, code, note = _row(database, rollout_id)
    assert (state, code) == ("failed", "rotation_blocked_precondition")
    assert note == report.failure and note
    # Failed rows are not driven again until retried.
    assert _drive(settings, database) == []
    assert len(owners.reports) == 1


def test_a_handoff_older_than_the_checkpoint_request_never_counts(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owners = Owners(database, tmp_path)
    owners.install(monkeypatch)
    # A handoff from an EARLIER episode is already submitted.
    owners.submit_checkpoint()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE handoffs SET created_at = '2026-09-01T00:00:00+00:00' "
            "WHERE cell_id = ?",
            (ALPHA_CELL,),
        )
    rollout_id = _apply(database, tmp_path, "real-3")

    assert _drive(settings, database) == [("replacing", "awaiting_checkpoint")]
    assert _drive(settings, database) == [("replacing", "awaiting_checkpoint")]
    assert owners.reports == []
    assert _row(database, rollout_id) == ("pending", None, "awaiting_checkpoint")


def test_reverting_after_the_checkpoint_was_filed_names_rotate_lead(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owners = Owners(database, tmp_path)
    owners.install(monkeypatch)
    profiles = _profiles(database, tmp_path)
    rollout_id = _apply(database, tmp_path, "real-4")
    before = profiles.revert(rollout_id, requested_by="operator-test")
    # Reverted before any checkpoint was filed: nothing to finish.
    assert before.next_command is None

    rollout_id = _apply(database, tmp_path, "real-5")
    assert _drive(settings, database) == [("replacing", "awaiting_checkpoint")]
    outcome = profiles.revert(rollout_id, requested_by="operator-test")
    assert outcome.code == "reverted"
    assert outcome.next_command == (
        f"hermes-orchestrator rotate-lead --cell {ALPHA_CELL}"
    )
    assert outcome.as_dict()["next_command"] == outcome.next_command
    # The driver no longer drives the reverted worker.
    assert _drive(settings, database) == []


@pytest.mark.asyncio
async def test_the_daemon_step_records_an_owner_exception_and_says_so(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rollout_id = _apply(database, tmp_path, "real-6")

    def unavailable(settings: Any, runtime: Any) -> Any:
        raise RuntimeError("rotation collaborators unavailable")

    monkeypatch.setattr(cli, "_open_rotation_collaborators", unavailable)
    runtime = _runtime(database)

    await cli._run_daemon(
        FakeService(),
        once=True,
        interval=60,
        profile_worker_rollouts=lambda: cli._drive_profile_worker_rollouts(
            settings, runtime
        ),
    )

    assert _row(database, rollout_id) == (
        "failed",
        "owner_error",
        "RuntimeError: rotation collaborators unavailable",
    )
    assert (
        f"profile rollout {rollout_id} worker replacement failed: "
        "RuntimeError: rotation collaborators unavailable"
    ) in capsys.readouterr().err


@pytest.mark.asyncio
async def test_an_owner_exception_after_the_attempt_is_journaled_keeps_the_row(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Correction df7c9fc7 packet 1: the real ``LeadRotation.rotate``
    journals ``lead_rotation.attempt`` (its write-ahead claim) and then
    RAISES (the takeover preparation crashes -- not a ``RotationBlocked``,
    so the claim is left open). The daemon's continuation owns that
    attempt, so the row stays pending with the exception as its note --
    never ``owner_error`` -- and settles from the continuation's result
    with no second checkpoint request or rotate from the profile driver."""

    owners = Owners(database, tmp_path)
    owners.install(monkeypatch)
    _make_the_lane_rotatable(database, owners.pool)
    requests: list[str] = []
    real_request = owners.cells.request_rotation

    def counted_request(cell_id: str, *args: Any, **kwargs: Any) -> Any:
        requests.append(cell_id)
        return real_request(cell_id, *args, **kwargs)

    monkeypatch.setattr(owners.cells, "request_rotation", counted_request)
    real_prepare = owners.cells.prepare_takeover
    crashes: list[str] = []

    def crashing_prepare(cell_id: str, *args: Any, **kwargs: Any) -> Any:
        if not crashes:
            crashes.append(cell_id)
            raise RuntimeError("takeover preparation crashed")
        return real_prepare(cell_id, *args, **kwargs)

    monkeypatch.setattr(owners.cells, "prepare_takeover", crashing_prepare)
    rollout_id = _apply(database, tmp_path, "real-7")
    runtime = _runtime(database)

    async def tick() -> None:
        await cli._run_daemon(
            FakeService(),
            once=True,
            interval=60,
            database=database,
            profile_worker_rollouts=lambda: cli._drive_profile_worker_rollouts(
                settings, runtime
            ),
        )

    await tick()  # files the checkpoint
    handoff_id = owners.submit_checkpoint()
    await tick()  # ONE rotate: journals the attempt, then raises
    assert crashes == [ALPHA_CELL] and len(owners.reports) == 0
    requests_at_crash = len(requests)
    attempt = database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'lead_rotation.attempt' "
        "AND aggregate_id = ?",
        (handoff_id,),
    )
    assert attempt == 1
    state, code, note = _row(database, rollout_id)
    assert (state, code) == ("pending", None)
    # The cell holds the rotation FIFO's head, with the open attempt.
    assert note == "rotation_queued: RuntimeError: takeover preparation crashed"
    assert "worker replacement failed" not in capsys.readouterr().err
    # The daemon's continuation lists the open attempt as its own work.
    assert [work[:2] for work in cli._pending_rotation_work(database)] == [
        ("attempt", ALPHA_CELL)
    ]

    # Further profile ticks only report the continuation's ownership, and
    # keep the exception the attempt raised (minor 2).
    await tick()
    assert _row(database, rollout_id) == (
        "pending",
        None,
        "rotation_queued: RuntimeError: takeover preparation crashed",
    )

    # The REAL continuation (``_recover_pending_lead_rotations``, on the
    # same daemon tick) resumes the open attempt once its claim ages past
    # the liveness bound (the crashed owner never renews it).
    with database.transaction() as connection:
        connection.execute(
            "UPDATE events SET occurred_at = '2026-09-01T00:00:00+00:00' "
            "WHERE aggregate_id = ? AND event_type LIKE 'lead_rotation.%'",
            (handoff_id,),
        )
    await cli._run_daemon(
        FakeService(),
        once=True,
        interval=60,
        database=database,
        lead_rotation_recovery=lambda: cli._recover_pending_lead_rotations(
            settings, runtime, database
        ),
        profile_worker_rollouts=lambda: cli._drive_profile_worker_rollouts(
            settings, runtime
        ),
    )
    [report] = owners.reports
    assert (report.ok, report.phase) == (True, "complete")
    assert cli._rotation_continuation_owns(database, ALPHA_CELL) is None
    assert cli._pending_rotation_work(database) == ()
    # The successor's launch binds its package (the seater's own step,
    # doubled here) through the real binder: launch selection picks this
    # row's revision.
    generation = report.binding_generation
    with database.transaction() as connection:
        assert _binder(database, tmp_path).bind_seat_in(
            connection, ALPHA_CELL, generation, "alpha", "implementer"
        )

    await tick()
    assert _row(database, rollout_id)[:2] == ("done", None)
    assert _package(database, ALPHA_CELL, generation)["profile_revision"] == (
        database.scalar(
            "SELECT revision_id FROM profile_rollouts WHERE rollout_id = ?",
            (rollout_id,),
        )
    )
    # After the crash the driver never requested a checkpoint or rotated
    # again: one checkpoint request row, one attempt, one rotate call.
    assert len(requests) == requests_at_crash
    assert database.scalar(
        "SELECT count(*) FROM handoff_requests WHERE cell_id = ?", (ALPHA_CELL,)
    ) == 1
    assert database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'lead_rotation.attempt'"
    ) == 1
    assert crashes == [ALPHA_CELL] and len(owners.reports) == 1


@pytest.mark.asyncio
async def test_a_system_hold_stops_the_driver_until_release(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Correction df7c9fc7 packet 3: under the durable system hold the
    daemon's maintenance tick calls no owner and writes nothing to the
    row; after the hold is released the next tick drives it."""

    owners = Owners(database, tmp_path)
    owners.install(monkeypatch)
    _make_the_lane_rotatable(database, owners.pool)
    requests: list[str] = []
    real_request = owners.cells.request_rotation

    def counted_request(cell_id: str, *args: Any, **kwargs: Any) -> Any:
        requests.append(cell_id)
        return real_request(cell_id, *args, **kwargs)

    monkeypatch.setattr(owners.cells, "request_rotation", counted_request)
    rollout_id = _apply(database, tmp_path, "real-8")
    runtime = _runtime(database)
    driven: list[int] = []

    async def driver() -> object:
        driven.append(1)
        return await cli._drive_profile_worker_rollouts(settings, runtime)

    async def tick() -> None:
        await cli._run_daemon(
            FakeService(),
            once=True,
            interval=60,
            database=database,
            profile_worker_rollouts=driver,
        )

    def whole_row() -> tuple[Any, ...]:
        return tuple(
            database.execute(
                "SELECT * FROM profile_rollouts WHERE rollout_id = ?", (rollout_id,)
            ).fetchone()
        )

    events = EventStore(database)
    request_wind_down(database, events=events, actor="operator-test", reason="hold")
    before = whole_row()
    await tick()
    assert driven == [] and requests == []
    assert whole_row() == before
    assert database.scalar(
        "SELECT count(*) FROM handoff_requests WHERE cell_id = ?", (ALPHA_CELL,)
    ) == 0

    request_resume(database, events=events, actor="operator-test", reason="release")
    assert complete_resume(database, events=events).execution_allowed
    await tick()
    assert driven == [1] and requests == [ALPHA_CELL]
    assert _row(database, rollout_id) == ("pending", None, "awaiting_checkpoint")


def test_an_outranked_row_settles_without_touching_the_real_owners(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Correction df7c9fc7 packet 2: selected apply A, then a newer
    future_workers apply B that the worker's launch selection prefers.
    The daemon step settles A ``rollout_outranked`` with no
    ``request_checkpoint`` and no ``rotate``; a retry of A is refused
    with zero writes."""

    owners = Owners(database, tmp_path)
    owners.install(monkeypatch)
    requested: list[str] = []
    original = owners.cells.request_rotation

    def counted(*args: Any, **kwargs: Any) -> Any:
        requested.append(str(args[0] if args else kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(owners.cells, "request_rotation", counted)
    rollout_id = _apply(database, tmp_path, "outrank-a")
    profiles = _profiles(database, tmp_path)
    profiles.apply(
        scope="future_workers",
        document={"implementer": {"model": "opus"}},
        expected_revision=None,
        idempotency_key="outrank-b",
        requested_by="operator-test",
    )

    assert _drive(settings, database) == [("failed", "rollout_outranked")]
    assert requested == [] and owners.reports == []
    assert _row(database, rollout_id) == ("failed", "rollout_outranked", None)
    assert database.scalar("SELECT count(*) FROM handoff_requests") == 0

    def whole_row() -> tuple[Any, ...]:
        return tuple(
            database.execute(
                "SELECT * FROM profile_rollouts WHERE rollout_id = ?", (rollout_id,)
            ).fetchone()
        )

    before, events = whole_row(), database.scalar("SELECT count(*) FROM events")
    with pytest.raises(ValueError, match="rollout_outranked"):
        profiles.retry(rollout_id, requested_by="operator-test")
    assert whole_row() == before
    assert database.scalar("SELECT count(*) FROM events") == events
    assert _drive(settings, database) == []
    assert requested == [] and owners.reports == []


def _make_the_lane_rotatable(database: Database, pool: ProfilePool) -> None:
    """What a live alpha lane holds that INFRA-355's display fixture
    leaves out, so a real session rotation can complete: the
    development-lane lease on its cell's account (durable, and
    rehydrated into the pool as the daemon's start does) and the team's
    Builder member naming the cell's session."""

    with database.transaction() as connection:
        cell = connection.execute(
            "SELECT profile_alias, created_at FROM project_cells "
            "WHERE cell_id = ?",
            (ALPHA_CELL,),
        ).fetchone()
        connection.execute(
            "INSERT INTO profile_leases(profile_alias, project_key, state, "
            "acquired_at, lane_role) VALUES (?, 'alpha', 'active', ?, "
            "'development')",
            (cell["profile_alias"], cell["created_at"]),
        )
        connection.execute(
            "UPDATE project_teams SET fable_session_id = ? "
            "WHERE project_key = 'alpha' AND fable_cell_id = ?",
            (ALPHA_SESSION, ALPHA_CELL),
        )
    pool.restore(
        "alpha",
        str(cell["profile_alias"]),
        datetime.fromisoformat(str(cell["created_at"])),
    )


def test_an_outranking_apply_after_the_checkpoint_lets_the_rotation_finish(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critique of df7c9fc7, Important 1: once the row's checkpoint is
    filed, a newer future_workers apply B no longer settles the row
    ``rollout_outranked`` (that stranded the cell in handoff_required).
    The rotation the checkpoint started runs to completion; its new
    generation binds B, and the row settles ``replacement_not_adopted``."""

    owners = Owners(database, tmp_path)
    owners.install(monkeypatch)
    _make_the_lane_rotatable(database, owners.pool)
    rollout_id = _apply(database, tmp_path, "strand-a")
    assert _drive(settings, database) == [("replacing", "awaiting_checkpoint")]
    broadcast = _profiles(database, tmp_path).apply(
        scope="future_workers",
        document={"implementer": {"model": "opus"}},
        expected_revision=None,
        idempotency_key="strand-b",
        requested_by="operator-test",
    )
    # The checkpoint is filed: the outranking apply no longer settles the
    # row; the cell stays mid-checkpoint, driven.
    assert (
        database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = ?", (ALPHA_CELL,)
        )
        == "handoff_required"
    )
    assert _drive(settings, database) == [("replacing", "awaiting_checkpoint")]
    assert _row(database, rollout_id) == ("pending", None, "awaiting_checkpoint")

    # The incumbent answers; ONE real rotate runs to completion.
    owners.submit_checkpoint()
    assert _drive(settings, database) == [("replacing", None)]
    [report] = owners.reports
    assert (report.ok, report.phase) == (True, "complete")
    assert len(owners.seater.calls) == 1
    cell = database.execute(
        "SELECT state, session_id FROM project_cells WHERE cell_id = ?",
        (ALPHA_CELL,),
    ).fetchone()
    assert str(cell["state"]) == "active"
    assert str(cell["session_id"]) == report.replacement_session
    assert database.scalar("SELECT count(*) FROM rotation_queue") == 0

    # The successor's launch binds its package (the seater's own step,
    # doubled here) through the real binder: launch selection picks B.
    generation = report.binding_generation
    with database.transaction() as connection:
        assert _binder(database, tmp_path).bind_seat_in(
            connection, ALPHA_CELL, generation, "alpha", "implementer"
        )
    assert _package(database, ALPHA_CELL, generation)["profile_revision"] == (
        broadcast.rollout.revision_id
    )
    assert _drive(settings, database) == [("failed", "replacement_not_adopted")]
    assert _row(database, rollout_id)[:2] == ("failed", "replacement_not_adopted")
    # Settled: nothing further is driven, and no second rotation ran.
    assert _drive(settings, database) == []
    assert len(owners.reports) == 1
