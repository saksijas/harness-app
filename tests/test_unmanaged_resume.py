# ruff: noqa: F811 -- the review-lane pytest fixtures are imported by name
"""INFRA-534: seats cmux resumed without the harness channel are found
and restored by the daemon's own maintenance tick.

Every test drives ``cli._run_daemon(..., once=True)`` -- the production
maintenance entry -- over a real migrated SQLite database. Only the OS
boundary is faked: the process table (the live argv reader and the
liveness probe) and the launcher (the cmux seater for a Reviewer, the
cmux control port for a Builder's respawn). A Builder is restored by
the REAL ``RestoreChannel`` under the REAL ``LeadChildTracker``.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.channel_hub import (
    ChannelCapabilities,
    ChannelHub,
    channel_registration_status,
)
from hermes_orchestrator.channel_restore import RestoreChannel, RestoreChannelRefused
from hermes_orchestrator.cli import _run_daemon
from hermes_orchestrator.cmux import CmuxSurfaceRef, CmuxUnavailable
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.config import Settings
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_children import LeadChildTracker
from hermes_orchestrator.managed_launches import record_managed_launch
from hermes_orchestrator.profiles import ProfilePool
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.review_seat_lane import ReviewSeatRecovery
from hermes_orchestrator.reviewer_channel_store import SeatReviewerChannels
from hermes_orchestrator.reviewer_seats import ReviewerSeatRegistry
from hermes_orchestrator.unmanaged_resume import (
    UNMANAGED_RESUME_EVENT,
    UnmanagedResumeSweep,
    unmanaged_resume,
)
from tests.test_channel_hub import (
    Sidecar,
    issued_capability,
    register_message,
    seed_pending_correction,
)
from tests.test_channel_restore import AGENT, NOW, PR2, Fixture
from tests.test_lead_restart import root
from tests.test_review_seat_lane import (  # noqa: F401 -- pytest fixtures
    PROJECT,
    REVIEWER_SESSION,
    SEAT_CELL,
    FakeProcesses,
    FakeSeater,
    _seat_a_live_reviewer,
    active_seats,
    channel_of,
    channels,
    database,
    everything,
    pool,
    processes,
    profile_config_dirs,
    repo,
    settings,
    teams,
)
from tests.test_supervisor import FakeService


def _plain(session_id: str) -> list[str]:
    """What cmux ran on 2026-09-24: a plain resume, no channel flags."""

    return [
        "/Users/josystem/.local/bin/claude",
        "--resume",
        session_id,
        "--permission-mode",
        "bypassPermissions",
    ]


def _managed_command(session_id: str) -> str:
    return (
        "env CMUX_CLAUDE_HOOKS_DISABLED=1 claude --resume "
        f"{session_id} --dangerously-skip-permissions --model opus "
        f"--mcp-config /state/channels/{session_id}.json "
        "--dangerously-load-development-channels server:harness-control"
    )


def notices(database: Database) -> list[dict[str, Any]]:
    return [
        {"event_id": str(row["event_id"]), **json.loads(row["payload_json"])}
        for row in database.execute(
            "SELECT event_id, payload_json FROM events WHERE event_type = ? "
            "ORDER BY sequence",
            (UNMANAGED_RESUME_EVENT,),
        ).fetchall()
    ]


# -- Reviewer -----------------------------------------------------------------


class ArgvTable:
    """The live argv reader: one argv per session, ``[]`` when absent;
    :meth:`pid` is the matching pid reader."""

    def __init__(self) -> None:
        self.argv: dict[str, list[str]] = {}
        self.pids: dict[str, int] = {}

    def __call__(self, session_id: str) -> list[str]:
        return list(self.argv.get(session_id, []))

    def pid(self, session_id: str) -> int | None:
        return self.pids.get(session_id)


class ManagedSeater(FakeSeater):
    """The seater double, recording the channel-bearing managed command
    ``CmuxLeadSeater.ensure`` records, and the relaunched process."""

    def __init__(self, database: Database, table: ArgvTable) -> None:
        super().__init__(database)
        self._table = table

    async def ensure(self, **kwargs: Any) -> Any:
        result = await super().ensure(**kwargs)
        session_id = str(kwargs["session_id"])
        with self._database.transaction() as connection:  # type: ignore[union-attr]
            connection.execute(
                "UPDATE managed_launches SET command = ? WHERE cell_id = ? "
                "AND session_id = ?",
                (_managed_command(session_id), kwargs["cell_id"], session_id),
            )
        self._table.argv[session_id] = [
            "claude",
            *_managed_command(session_id).split(" claude ", 1)[1].split(),
        ]
        return result


@pytest.fixture
def argv_table() -> ArgvTable:
    return ArgvTable()


@pytest.fixture
def managed_seater(database: Database, argv_table: ArgvTable) -> ManagedSeater:
    return ManagedSeater(database, argv_table)


@pytest.fixture
def review_recovery(
    database: Database,
    channels: SeatReviewerChannels,
    teams: ProjectTeamService,
    settings: Settings,
    pool: ProfilePool,
    managed_seater: ManagedSeater,
    processes: FakeProcesses,
    profile_config_dirs: dict[str, Path],
    argv_table: ArgvTable,
) -> ReviewSeatRecovery:
    sessions = iter(f"22222222-0000-4000-8000-{index:012d}" for index in range(1, 50))
    from tests.test_review_seat_lane import NOW as REVIEW_NOW

    return ReviewSeatRecovery(
        database=database,
        events=EventStore(database),
        channels=channels,
        teams=teams,
        seats=ReviewerSeatRegistry(
            database,
            EventStore(database),
            profile_config_dirs=profile_config_dirs,
            now=lambda: REVIEW_NOW,
        ),
        profiles=pool,
        launcher=managed_seater,
        merger_runtime=lambda key: str(settings.roles.resolve(key, "merger").runtime),
        project_keys=(PROJECT,),
        worker_alive=processes,
        now=lambda: REVIEW_NOW,
        ids=lambda: next(sessions),
        argv_of=argv_table,
        pid_of=argv_table.pid,
    )


def _plain_resumed_reviewer(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    argv_table: ArgvTable,
    *,
    binding_lost: bool,
) -> None:
    """A managed Reviewer (launched WITH ``--mcp-config``) that cmux
    resumed plain: the hub closed its registration ``hub_lost``. In the
    live incident the startup reconciler had also marked its cmux
    binding ``lost`` (``channel_trust_unconfirmed``)."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    with database.transaction() as connection:
        connection.execute(
            "UPDATE managed_launches SET command = ? WHERE cell_id = ? "
            "AND session_id = ?",
            (_managed_command(REVIEWER_SESSION), SEAT_CELL, REVIEWER_SESSION),
        )
        connection.execute(
            "INSERT INTO channel_registrations(registration_id, project_key, "
            "cell_id, session_id, profile_alias, generation, state, "
            "connected_at, closed_at, close_reason, peer_pid, seat_pid) VALUES "
            "('reg-reviewer-1', ?, ?, ?, 'max-b', 1, 'closed', "
            "'2026-09-24T13:02:11+00:00', '2026-09-24T14:16:27+00:00', "
            "'hub_lost', 71234, 71200)",
            (PROJECT, SEAT_CELL, REVIEWER_SESSION),
        )
        if binding_lost:
            connection.execute(
                "UPDATE cmux_surface_bindings SET state = 'lost' "
                "WHERE cell_id = ? AND state = 'active'",
                (SEAT_CELL,),
            )
    processes.answers[REVIEWER_SESSION] = True
    argv_table.argv[REVIEWER_SESSION] = _plain(REVIEWER_SESSION)
    argv_table.pids[REVIEWER_SESSION] = 71200


@pytest.mark.parametrize("binding_lost", [False, True], ids=["bound", "lost"])
def test_a_plain_resumed_reviewer_is_relaunched_exactly_once(
    database: Database,
    teams: ProjectTeamService,
    review_recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    managed_seater: ManagedSeater,
    argv_table: ArgvTable,
    binding_lost: bool,
) -> None:
    _plain_resumed_reviewer(
        database,
        teams,
        review_recovery,
        processes,
        argv_table,
        binding_lost=binding_lost,
    )
    assert channel_of(database) == (SEAT_CELL, 1, "ready")

    asyncio.run(
        _run_daemon(
            FakeService(),
            once=True,
            interval=60,
            database=database,
            review_seat_recovery=review_recovery,
        )
    )

    assert len(managed_seater.calls) == 1
    session = str(managed_seater.calls[0]["session_id"])
    assert session != REVIEWER_SESSION
    assert managed_seater.calls[0]["cell_id"] == SEAT_CELL
    assert active_seats(database) == [
        (2, session, managed_seater.calls[0]["profile_alias"])
    ]
    assert channel_of(database) == (SEAT_CELL, 2, "ready")
    [notice] = notices(database)
    assert notice["role"] == "reviewer"
    assert (notice["cell_id"], notice["session_id"]) == (SEAT_CELL, REVIEWER_SESSION)
    assert notice["close_reason"] == "hub_lost"
    assert notice["registration_id"] == "reg-reviewer-1"
    assert "start-lane --project demo --lane review" in notice["action"]
    assert "resumed without its harness channel" in notice["message"]
    # A lost binding leaves ``ensure`` nothing to retire, so the notice
    # names the old plain process and how to clear it.
    assert notice["pid"] == 71200
    assert "`kill 71200`" in notice["clear"]

    # Replayed ticks: the relaunched session carries the channel flags
    # and is alive, so nothing launches again and nothing is journaled.
    processes.answers[session] = True
    before = everything(database)
    for _ in range(2):
        asyncio.run(
            _run_daemon(
                FakeService(),
                once=True,
                interval=60,
                database=database,
                review_seat_recovery=review_recovery,
            )
        )
    assert len(managed_seater.calls) == 1
    assert everything(database) == before


def test_a_reviewer_with_its_channel_flags_is_left_untouched(
    database: Database,
    teams: ProjectTeamService,
    review_recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    managed_seater: ManagedSeater,
    argv_table: ArgvTable,
) -> None:
    """Same closed registration, but the live seat runs WITH
    ``--mcp-config`` (e.g. its sidecar is mid-reconnect): not ours."""

    _plain_resumed_reviewer(
        database,
        teams,
        review_recovery,
        processes,
        argv_table,
        binding_lost=False,
    )
    argv_table.argv[REVIEWER_SESSION] = _managed_command(REVIEWER_SESSION).split()[2:]
    before = everything(database)

    asyncio.run(
        _run_daemon(
            FakeService(),
            once=True,
            interval=60,
            database=database,
            review_seat_recovery=review_recovery,
        )
    )

    assert managed_seater.calls == []
    after = everything(database)
    # The daemon's own first-pass graph-repair stamp is not the seat's.
    after.pop("work_graph_repair"), before.pop("work_graph_repair")
    assert after == before


# -- Builder ------------------------------------------------------------------


@pytest.fixture(params=[AGENT, PR2], ids=lambda shape: shape.name)
def bfx(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    base = tmp_path / "builder"
    base.mkdir()
    opened = Database.open(base / "state.db")
    bindings = CmuxSurfaceBindings(
        database=opened, events=EventStore(opened), now=lambda: NOW
    )
    try:
        yield Fixture(opened, bindings, base, request.param)
    finally:
        opened.close()


def _table_argv(fx: Fixture) -> Callable[[str], list[str]]:
    """``live_claude_argv`` over the fake process table."""

    def read(session_id: str) -> list[str]:
        matches = [
            list(process.argv)
            for process in fx.table
            if session_id in process.argv and "--resume" in process.argv
        ]
        return matches[0] if len(matches) == 1 else []

    return read


def _table_pid(fx: Fixture) -> Callable[[str], int | None]:
    def read(session_id: str) -> int | None:
        matches = [
            int(process.pid)
            for process in fx.table
            if session_id in process.argv and "--resume" in process.argv
        ]
        return matches[0] if len(matches) == 1 else None

    return read


def _real_restore(fx: Fixture, children: LeadChildTracker) -> RestoreChannel:
    """The REAL ``RestoreChannel`` over the fake cmux port and process
    table: after the respawn the relaunched seat (pid 9001) hosts its
    sidecar, which registers."""

    def _root_probe(session_id: str) -> object | None:
        if not fx.port.respawn_calls:
            return fx.root_probe(session_id)
        return root(9001)

    async def _sleep(_seconds: float) -> None:
        await asyncio.sleep(0)
        if fx.port.respawn_calls and not fx.database.scalar(
            "SELECT COUNT(*) FROM channel_registrations WHERE state = 'active'"
        ):
            fx.register_replacement()

    return fx.operation(children=children, root_probe=_root_probe, sleep=_sleep)


def _sweep(
    fx: Fixture,
    children: LeadChildTracker,
    *,
    clock: Callable[[], datetime] = lambda: NOW,
) -> UnmanagedResumeSweep:
    return UnmanagedResumeSweep(
        fx.database,
        children=children,
        restore=lambda: _real_restore(fx, children),
        argv_of=_table_argv(fx),
        pid_of=_table_pid(fx),
        wait_seconds=8,
        now=clock,
    )


def _tick(fx: Fixture, sweep: UnmanagedResumeSweep) -> None:
    asyncio.run(
        _run_daemon(
            FakeService(),
            once=True,
            interval=60,
            database=fx.database,
            unmanaged_resume_sweep=sweep,
        )
    )


def _refusals(fx: Fixture) -> int:
    return int(
        fx.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type IN "
            "('channel_restore.refused', 'lead_restart.refused')"
        )
    )


def test_a_busy_builder_waits_then_is_restored_once_its_children_finish(
    bfx: Fixture,
) -> None:
    fx = bfx
    fx.seed()  # hub_lost registration, managed launch WITH --mcp-config
    assert "--mcp-config" not in fx.table[0].argv  # the plain resume
    children = fx.real_children()
    children.child_started(fx.shape.session, "child-a")
    sweep = _sweep(fx, children)

    # Two ticks while the child runs: never restarted, never refused,
    # one notice for the episode.
    _tick(fx, sweep)
    _tick(fx, sweep)

    assert fx.port.respawn_calls == []
    assert _refusals(fx) == 0
    [notice] = notices(fx.database)
    assert notice["role"] == "builder"
    assert (notice["cell_id"], notice["session_id"]) == (
        fx.shape.cell,
        fx.shape.session,
    )
    assert notice["active_children"] == 1
    assert notice["close_reason"] == "hub_lost"
    assert notice["pid"] == 1001
    assert "`kill 1001`" in notice["clear"]
    launch_id = fx.database.scalar(
        "SELECT launch_id FROM managed_launches WHERE cell_id = ? AND session_id = ?",
        (fx.shape.cell, fx.shape.session),
    )
    assert notice["event_id"] == f"unmanaged-resume:{launch_id}"
    assert f"restore-channel --project {fx.shape.project}" in notice["action"]
    assert "restoring at next idle" in notice["message"]

    # The child finishes: the next tick restores the channel through
    # restore-channel, in the seat's own surface.
    children.child_completed(fx.shape.session, "child-a")
    _tick(fx, sweep)

    assert len(fx.port.respawn_calls) == 1
    command = fx.port.respawn_calls[0][1]
    assert f"--mcp-config {fx.config_path}" in command
    assert f"--resume {fx.shape.session}" in command
    status = channel_registration_status(
        fx.database, cell_id=fx.shape.cell, session_id=fx.shape.session
    )
    assert status.active
    assert _refusals(fx) == 0

    # Replayed ticks: an already-restored seat is a no-op.
    before = fx.database.scalar("SELECT COUNT(*) FROM events")
    _tick(fx, sweep)
    _tick(fx, sweep)
    assert len(fx.port.respawn_calls) == 1
    assert fx.database.scalar("SELECT COUNT(*) FROM events") == before
    assert len(notices(fx.database)) == 1


def test_an_idle_builder_is_restored_on_the_first_tick(bfx: Fixture) -> None:
    fx = bfx
    fx.seed()
    sweep = _sweep(fx, fx.real_children())

    _tick(fx, sweep)

    assert len(fx.port.respawn_calls) == 1
    assert channel_registration_status(
        fx.database, cell_id=fx.shape.cell, session_id=fx.shape.session
    ).active
    [notice] = notices(fx.database)
    assert notice["active_children"] == 0


def test_a_crash_after_the_notice_converges_without_a_second_notice(
    bfx: Fixture,
) -> None:
    """The notice was written, then the daemon died before restoring:
    a fresh sweep (a restarted daemon) re-detects the same launch and
    restores it; the episode's notice is not written again."""

    fx = bfx
    fx.seed()
    children = fx.real_children()
    children.child_started(fx.shape.session, "child-a")
    _tick(fx, _sweep(fx, children))
    assert len(notices(fx.database)) == 1
    children.child_completed(fx.shape.session, "child-a")

    _tick(fx, _sweep(fx, children))

    assert len(fx.port.respawn_calls) == 1
    assert len(notices(fx.database)) == 1


@pytest.mark.parametrize("shape", ["flags-present", "registration-active"])
def test_a_healthy_builder_is_left_untouched(bfx: Fixture, shape: str) -> None:
    fx = bfx
    if shape == "flags-present":
        # The live seat carries its channel (a transient hub_lost the
        # sidecar will reconnect on its own).
        fx.seed()
        fx.table[:] = [fx.seat_process(argv=fx.anchored_argv())]
    else:
        fx.seed(
            registration_state="active",
            closed_at=None,
            close_reason=None,
            connected_at=NOW - timedelta(hours=1),
        )
    before = fx.database.scalar("SELECT COUNT(*) FROM events")
    sweep = _sweep(fx, fx.real_children())

    _tick(fx, sweep)
    _tick(fx, sweep)

    assert fx.port.respawn_calls == []
    assert fx.database.scalar("SELECT COUNT(*) FROM events") == before
    assert notices(fx.database) == []


def test_a_hand_launched_builder_is_never_adopted(bfx: Fixture) -> None:
    """No managed launch recorded with ``--mcp-config``: Harness never
    launched this seat with a channel, so the detector never matches
    and the process table is not even read."""

    fx = bfx
    fx.seed(launch_command=None)
    probed: list[str] = []

    def argv_of(session_id: str) -> list[str]:
        probed.append(session_id)
        return _table_argv(fx)(session_id)

    assert (
        unmanaged_resume(
            fx.database,
            cell_id=fx.shape.cell,
            session_id=fx.shape.session,
            argv_of=argv_of,
        )
        is None
    )
    assert probed == []


def test_an_ambiguous_process_table_is_not_a_finding(bfx: Fixture) -> None:
    fx = bfx
    fx.seed()
    fx.table.append(fx.seat_process(pid=1002))
    assert (
        unmanaged_resume(
            fx.database,
            cell_id=fx.shape.cell,
            session_id=fx.shape.session,
            argv_of=_table_argv(fx),
        )
        is None
    )


def test_a_held_system_surfaces_the_notice_but_does_not_restore(
    bfx: Fixture,
) -> None:
    fx = bfx
    fx.seed()
    sweep = _sweep(fx, fx.real_children())

    outcomes = asyncio.run(sweep.tick(restore_allowed=False))

    assert [outcome.status for outcome in outcomes] == ["held"]
    assert fx.port.respawn_calls == []
    assert len(notices(fx.database)) == 1


def test_a_cmux_unavailable_refusal_is_retried_after_the_interval(
    bfx: Fixture,
) -> None:
    """Right after the cmux restart that causes this incident cmux may
    not answer yet. The refusal is not parked for good: inside the retry
    interval the sweep leaves it alone (one journaled refusal, not one
    per tick); after it, the Builder is restored once cmux is back."""

    fx = bfx
    fx.seed(anchor_at_active=True)
    answering = (fx.port.live_workspace_uuids, fx.port.workspace_processes)

    async def refuse_listing() -> frozenset[str]:
        raise CmuxUnavailable("cmux: socket not answering")

    async def refuse_every_read(_workspace_uuid: str) -> tuple[object, ...]:
        raise CmuxUnavailable("cmux: socket not answering")

    fx.port.live_workspace_uuids = refuse_listing  # type: ignore[method-assign]
    fx.port.workspace_processes = refuse_every_read  # type: ignore[method-assign]
    clock = [NOW]
    sweep = _sweep(fx, fx.real_children(), clock=lambda: clock[0])

    [first] = asyncio.run(sweep.tick())
    assert (first.status, first.detail) == ("restore_refused", "cmux_unavailable")
    assert _refusals(fx) == 1

    # Ticks inside the interval: not retried, not re-journaled.
    clock[0] = NOW + timedelta(seconds=60)
    _tick(fx, sweep)
    _tick(fx, sweep)
    assert _refusals(fx) == 1
    assert fx.port.respawn_calls == []

    # cmux answers again and the interval has passed: restored.
    fx.port.live_workspace_uuids, fx.port.workspace_processes = answering  # type: ignore[method-assign]
    clock[0] = NOW + timedelta(seconds=301)
    _tick(fx, sweep)

    assert len(fx.port.respawn_calls) == 1
    assert channel_registration_status(
        fx.database, cell_id=fx.shape.cell, session_id=fx.shape.session
    ).active
    assert _refusals(fx) == 1
    assert len(notices(fx.database)) == 1


def test_a_durable_refusal_is_attempted_and_reported_once(bfx: Fixture) -> None:
    """``seat_not_alive`` is not ``cmux_unavailable``: no clock fixes it,
    only an operator. The sweep still surfaces it once as
    ``restore_refused`` -- the same one-report-per-cause dedup
    :attr:`ReviewSeatRecovery._reported_failures` gives a failed
    Reviewer relaunch -- but never retries it, even long after
    ``RESTORE_RETRY_SECONDS`` has passed."""

    fx = bfx
    fx.seed(anchor_at_active=True)

    class _RefusingRestore:
        def __init__(self) -> None:
            self.calls = 0

        async def run(self, cell_id: str, *, wait_seconds: int = 90) -> object:
            self.calls += 1
            raise RestoreChannelRefused("seat_not_alive", "no live root")

    restore = _RefusingRestore()
    clock = [NOW]
    sweep = UnmanagedResumeSweep(
        fx.database,
        children=fx.real_children(),
        restore=lambda: restore,
        argv_of=_table_argv(fx),
        pid_of=_table_pid(fx),
        wait_seconds=8,
        now=lambda: clock[0],
    )

    [first] = asyncio.run(sweep.tick())
    assert (first.status, first.detail) == ("restore_refused", "seat_not_alive")
    assert restore.calls == 1

    # Long after any transient-refusal retry interval: still parked,
    # still attempted exactly once, still the same reason reported.
    clock[0] = NOW + timedelta(seconds=10_000)
    [second] = asyncio.run(sweep.tick())
    assert (second.status, second.detail) == ("refused_earlier", "seat_not_alive")
    assert restore.calls == 1


# -- Two-seat same-boot incident (INFRA-332) -----------------------------------
#
# The 2026-09-24 incident this slice proves the mechanism against: cmux
# resumed TWO Builders plain in the SAME boot -- one on each of the two
# live shapes ``test_channel_restore`` already names (``AGENT`` and
# ``PR2``). The prior tests in this module (and ``bfx`` above) only ever
# seed ONE seat per database, so a per-seat mixup in ``_builder_seats``'s
# scan, ``unmanaged_resume``'s detection, ``UnmanagedResumeSweep``'s
# restore dispatch, or ``ChannelHub``'s per-session delivery would never
# surface there. The test below seeds both seats' schema-shaped rows
# (distinct cell, session and, for the channel-delivery half, packet
# ids) into ONE shared database and asserts neither seat's identity,
# notice, restore call or pending event ever crosses into the other's.


def _seed_builder_seat(
    database: Database,
    bindings: CmuxSurfaceBindings,
    shape: Any,
    *,
    ref: CmuxSurfaceRef,
    registration_id: str,
    peer_pid: int,
    seat_pid: int,
) -> None:
    """The durable rows one same-boot ``hub_lost`` Builder incident
    leaves behind for exactly one seat: an active lead binding (marked
    classic, matching every other registration test in this suite), a
    managed launch WITH ``--mcp-config`` (the detector's opt-in proof),
    its closed ``hub_lost`` registration, and the project's active
    development cell a correction resolves against. Every row id here
    is unique to ``shape`` so two seats seed side by side in the ONE
    shared database this test drives without colliding."""

    binding = bindings.bind_lead(
        project_key=shape.project,
        cell_id=shape.cell,
        session_id=shape.session,
        profile_alias=shape.profile,
        ref=ref,
    )
    bindings.record_classic(binding.binding_id, shape.session)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?)",
            (
                shape.cell,
                shape.project,
                shape.profile,
                shape.session,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO channel_registrations(registration_id, project_key, "
            "cell_id, session_id, profile_alias, generation, state, "
            "connected_at, closed_at, close_reason, peer_pid, seat_pid) "
            "VALUES (?, ?, ?, ?, ?, 1, 'closed', ?, ?, 'hub_lost', ?, ?)",
            (
                registration_id,
                shape.project,
                shape.cell,
                shape.session,
                shape.profile,
                (NOW - timedelta(hours=2)).isoformat(),
                (NOW - timedelta(hours=1)).isoformat(),
                peer_pid,
                seat_pid,
            ),
        )
    record_managed_launch(
        database,
        cell_id=shape.cell,
        session_id=shape.session,
        generation=1,
        settings_sha256=None,
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
        command=_managed_command(shape.session),
        now=lambda: NOW - timedelta(hours=3),
    )


class _TwoSeatRestore:
    """The ``_Restore`` double for this test only: dispatches by
    ``cell_id`` against exactly the two seeded seats, so a call routed
    to the wrong seat's cell_id raises ``KeyError`` instead of silently
    restoring the wrong shape. Its "restore" effect is the one durable
    fact ``UnmanagedResumeSweep`` actually depends on afterward: a
    fresh ACTIVE ``channel_registrations`` row for that exact (cell,
    session) -- never the other seat's."""

    def __init__(self, database: Database, seats: dict[str, Any]) -> None:
        self._database = database
        self._seats = seats
        self.calls: list[str] = []

    async def run(self, cell_id: str, *, wait_seconds: int = 90) -> object:
        self.calls.append(cell_id)
        shape = self._seats[cell_id]
        with self._database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_registrations(registration_id, "
                "project_key, cell_id, session_id, profile_alias, "
                "generation, state, connected_at, closed_at, "
                "close_reason, peer_pid, seat_pid) VALUES "
                "(?, ?, ?, ?, ?, 2, 'active', ?, NULL, NULL, ?, ?)",
                (
                    f"reg-{shape.name}-restored",
                    shape.project,
                    shape.cell,
                    shape.session,
                    shape.profile,
                    NOW.isoformat(),
                    4000,
                    9000,
                ),
            )
        return object()


def test_two_builder_seats_in_one_boot_incident_are_isolated_end_to_end() -> None:
    """Two Builders, ``AGENT`` and ``PR2``, resumed plain by the SAME
    cmux crash in the SAME boot, over the ONE shared database a real
    daemon actually has: each must be detected, notified and restored
    strictly on its own (cell, session) -- never the other's -- and,
    once its channel is back, its own pending correction (a distinct
    packet id per seat) must reach only its own sidecar connection."""

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        database = Database.open(base / "state.db")
        try:
            bindings = CmuxSurfaceBindings(
                database=database, events=EventStore(database), now=lambda: NOW
            )
            seat_a, seat_b = AGENT, PR2
            _seed_builder_seat(
                database,
                bindings,
                seat_a,
                ref=CmuxSurfaceRef(workspace_uuid="a" * 8, surface_uuid="1" * 8),
                registration_id="reg-agent-closed",
                peer_pid=3001,
                seat_pid=1001,
            )
            _seed_builder_seat(
                database,
                bindings,
                seat_b,
                ref=CmuxSurfaceRef(workspace_uuid="b" * 8, surface_uuid="2" * 8),
                registration_id="reg-pr2-closed",
                peer_pid=3002,
                seat_pid=1002,
            )

            control = ControlOperations(
                database, events=EventStore(database), now=lambda: NOW
            )
            children = LeadChildTracker(database, control=control, now=lambda: NOW)
            restore = _TwoSeatRestore(
                database, {seat_a.cell: seat_a, seat_b.cell: seat_b}
            )
            pids = {seat_a.session: 1001, seat_b.session: 1002}
            sweep = UnmanagedResumeSweep(
                database,
                children=children,
                restore=lambda: restore,
                argv_of=_plain,
                pid_of=lambda session_id: pids[session_id],
                wait_seconds=8,
                now=lambda: NOW,
            )

            # -- detection, notice and restore: each seat on its own.
            outcomes = asyncio.run(sweep.tick())

            assert {outcome.cell_id for outcome in outcomes} == {
                seat_a.cell,
                seat_b.cell,
            }
            assert all(outcome.status == "restored" for outcome in outcomes)
            by_outcome_cell = {outcome.cell_id: outcome for outcome in outcomes}
            assert by_outcome_cell[seat_a.cell].session_id == seat_a.session
            assert by_outcome_cell[seat_b.cell].session_id == seat_b.session
            assert sorted(restore.calls) == sorted([seat_a.cell, seat_b.cell])

            all_notices = notices(database)
            assert len(all_notices) == 2
            by_notice_cell = {notice["cell_id"]: notice for notice in all_notices}
            assert set(by_notice_cell) == {seat_a.cell, seat_b.cell}
            assert by_notice_cell[seat_a.cell]["session_id"] == seat_a.session
            assert by_notice_cell[seat_a.cell]["pid"] == 1001
            assert by_notice_cell[seat_b.cell]["session_id"] == seat_b.session
            assert by_notice_cell[seat_b.cell]["pid"] == 1002
            # Neither seat's identity leaked into the other's notice.
            assert by_notice_cell[seat_a.cell]["session_id"] != seat_b.session
            assert by_notice_cell[seat_b.cell]["session_id"] != seat_a.session

            for shape in (seat_a, seat_b):
                status = channel_registration_status(
                    database, cell_id=shape.cell, session_id=shape.session
                )
                assert status.active

            # -- delivery isolation: each seat's own pending correction
            # (a distinct packet id per seat) reaches only its own
            # sidecar connection over the REAL ChannelHub.
            capabilities = ChannelCapabilities(
                database=database, state_dir=base / "state"
            )
            with tempfile.TemporaryDirectory() as short:
                socket_path = Path(short) / "hub.sock"
                hub = ChannelHub(
                    database=database,
                    bindings=bindings,
                    capabilities=capabilities,
                    socket_path=socket_path,
                )

                async def _drive() -> None:
                    await hub.start()
                    try:
                        sidecar_a = await Sidecar.connect(socket_path)
                        await sidecar_a.send(
                            register_message(
                                issued_capability(
                                    capabilities, session_id=seat_a.session
                                ),
                                project=seat_a.project,
                                cell_id=seat_a.cell,
                                session_id=seat_a.session,
                                profile=seat_a.profile,
                                generation=1,
                            )
                        )
                        assert await sidecar_a.receive() == {
                            "op": "registered",
                            "proto": 1,
                        }

                        sidecar_b = await Sidecar.connect(socket_path)
                        await sidecar_b.send(
                            register_message(
                                issued_capability(
                                    capabilities, session_id=seat_b.session
                                ),
                                project=seat_b.project,
                                cell_id=seat_b.cell,
                                session_id=seat_b.session,
                                profile=seat_b.profile,
                                generation=1,
                            )
                        )
                        assert await sidecar_b.receive() == {
                            "op": "registered",
                            "proto": 1,
                        }

                        correction_a = "1" * 32
                        correction_b = "2" * 32
                        seed_pending_correction(
                            database,
                            correction_id=correction_a,
                            project_key=seat_a.project,
                        )
                        seed_pending_correction(
                            database,
                            correction_id=correction_b,
                            project_key=seat_b.project,
                        )
                        await hub.publish(
                            kind="HERMES_CORRECTION_READY",
                            packet_id=correction_a,
                            cell_id=seat_a.cell,
                            session_id=seat_a.session,
                        )
                        await hub.publish(
                            kind="HERMES_CORRECTION_READY",
                            packet_id=correction_b,
                            cell_id=seat_b.cell,
                            session_id=seat_b.session,
                        )

                        received_a = await sidecar_a.receive()
                        received_b = await sidecar_b.receive()
                        assert received_a["packet_id"] == correction_a
                        assert received_b["packet_id"] == correction_b

                        # No cross-talk: nothing further ever crosses
                        # either connection.
                        with pytest.raises(asyncio.TimeoutError):
                            await asyncio.wait_for(
                                sidecar_a.reader.readline(), timeout=0.3
                            )
                        with pytest.raises(asyncio.TimeoutError):
                            await asyncio.wait_for(
                                sidecar_b.reader.readline(), timeout=0.3
                            )
                        await sidecar_a.close()
                        await sidecar_b.close()
                    finally:
                        await hub.stop()

                asyncio.run(_drive())
        finally:
            database.close()
