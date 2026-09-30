"""INFRA-577: a daemon restart must not lose a LIVE seat's cmux binding,
``board`` shows a lost Builder/Reviewer binding with its clearing
command, and ``restore-channel`` relinks a live seat -- a Reviewer seat
included -- without respawning it.

Acceptance (a)-(e) drive the real entry points: the restart reconciler
(``CmuxSurfaceReconciler.reconcile``), ``RestoreChannel.relink``/``run``,
the ``board`` and ``restore-channel`` CLI commands, over a migrated
temp database seeded in the production schema's own shape and real,
distinct uuids."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import cli
from hermes_orchestrator.channel_restore import (
    ChannelAlreadyActive,
    ChannelRelinked,
    RestoreChannelRefused,
)
from hermes_orchestrator.cmux import CmuxSurfaceProcesses, CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import (
    LIVE_SEAT_UNPROVEN,
    RELINKED_EVENT,
    UNATTRIBUTED_EVENT,
    CmuxBindingConflict,
    CmuxSurfaceBindings,
    unattributed_live_bindings,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.explain import _seat_binding_fences
from hermes_orchestrator.process_identity import ProcessCandidate
from tests import test_cli as cli_tests
from tests import test_cmux_surfaces as surfaces_tests
from tests.test_channel_restore import NOW, Fixture, Shape

# -- shared identities ------------------------------------------------------

PROJECT = "agent-orchestration"
REVIEWER_CELL = f"reviewer-seat:{PROJECT}"
REVIEWER_SESSION = "f618fc9c-2966-424e-98d7-1df809e4d523"
OTHER_SESSION = "3b0e6a51-7d0c-4c1e-9a55-2f6c3f1d8e42"
SEAT_PID = 1001
#: The surface the seat was bound to before cmux re-minted its UUIDs.
OLD = CmuxSurfaceRef(
    workspace_uuid="8d1e2f47-5c3a-4b6e-9f10-2a7b3c4d5e61",
    surface_uuid="0a9b8c7d-6e5f-4a3b-8c2d-1e0f9a8b7c6d",
)
#: Where the SAME live seat runs after the restart.
NEW = CmuxSurfaceRef(
    workspace_uuid="C2D3E4F5-A6B7-4C8D-9E0F-1A2B3C4D5E6F",
    surface_uuid="F6E5D4C3-B2A1-4F0E-8D9C-8B7A6F5E4D3C",
)
REVIEWER = Shape(
    name="reviewer",
    project=PROJECT,
    cell=REVIEWER_CELL,
    session=REVIEWER_SESSION,
    profile="max-d",
    surface_generation=3,
    worker_generation=3,
    stale_config_generation=4,
    cwd="/Users/josystem/hermes-orchestrator-live",
    anchor_runtime="d64099453a5e389830650cfff38d10c2d31ee4c4",
)


def _register(
    database: Database,
    registration_id: str,
    *,
    cell_id: str,
    session_id: str,
    profile_alias: str,
    generation: int,
    seat_pid: int | None,
    state: str = "closed",
    project_key: str = PROJECT,
    connected_at: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations(registration_id, project_key, "
            "cell_id, session_id, profile_alias, generation, state, "
            "connected_at, closed_at, close_reason, peer_pid, seat_pid) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 3001, ?)",
            (
                registration_id,
                project_key,
                cell_id,
                session_id,
                profile_alias,
                generation,
                state,
                # Registered after the seat process started (the fixtures'
                # seat roots start at or before NOW - 200 s).
                connected_at or (NOW - timedelta(minutes=2)).isoformat(),
                None if state == "active" else NOW.isoformat(),
                None if state == "active" else "hub_lost",
                seat_pid,
            ),
        )


def _snapshot(database: Database) -> dict[str, Any]:
    return {
        "bindings": [
            dict(row)
            for row in database.execute(
                "SELECT * FROM cmux_surface_bindings ORDER BY binding_id"
            ).fetchall()
        ],
        "registrations": [
            dict(row)
            for row in database.execute(
                "SELECT * FROM channel_registrations ORDER BY registration_id"
            ).fetchall()
        ],
        "classic": [
            dict(row)
            for row in database.execute(
                "SELECT * FROM cmux_classic_seats ORDER BY binding_id"
            ).fetchall()
        ],
        "relinked": database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?", (RELINKED_EVENT,)
        ),
    }


# -- (a)/(b): the restart reconciler ---------------------------------------


class ProcessPort(surfaces_tests.FakePort):
    """The reconciler's fake cmux plus cmux's per-workspace process
    accounting (``top --workspace --processes``)."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.workspaces: dict[str, dict[str, list[int]]] = {}

    async def live_workspace_uuids(self) -> frozenset[str]:
        return frozenset(self.workspaces)

    async def workspace_processes(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceProcesses, ...]:
        from hermes_orchestrator.cmux import CmuxUnavailable

        surfaces = self.workspaces.get(workspace_uuid)
        if surfaces is None:
            raise CmuxUnavailable("cmux top: no such workspace")
        return tuple(
            CmuxSurfaceProcesses(
                pane_uuid="pane",
                surface_uuid=surface,
                process_names=tuple("claude" for _ in pids),
                process_ids=tuple(pids),
            )
            for surface, pids in surfaces.items()
        )


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def surface_bindings(database: Database) -> CmuxSurfaceBindings:
    counter = iter(range(1, 100))
    return CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
        ids=lambda: f"binding-{next(counter)}",
    )


def _confirmed_demo_seat(
    database: Database, bindings: CmuxSurfaceBindings, *, session_id: str
) -> Any:
    """The demo cell's lead, confirmed exactly as seating leaves it:
    classic evidence for its binding and session, and the hub's accepted
    registration naming the live seat pid at its generation."""

    binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=session_id,
        profile_alias="max-a",
        ref=surfaces_tests.LEAD,
    )
    bindings.record_classic(binding.binding_id, session_id)
    return binding


def _root(
    session_id: str,
    pid: int = SEAT_PID,
    *,
    ppid: int = 1,
    create_time: float = 1.0,
) -> ProcessCandidate:
    return ProcessCandidate(
        pid=pid,
        ppid=ppid,
        argv=("claude", "--resume", session_id),
        create_time=create_time,
        cwd="/repos/demo",
    )


def _lost_reason(database: Database, binding_id: str) -> str | None:
    row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'cmux_binding.lost' "
        "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
        (binding_id,),
    ).fetchone()
    return None if row is None else json.loads(row["payload_json"])["reason"]


def test_a_restart_follows_a_live_confirmed_seat_whose_surface_moved(
    database: Database, surface_bindings: CmuxSurfaceBindings
) -> None:
    session = surfaces_tests.SESSION
    binding = _confirmed_demo_seat(database, surface_bindings, session_id=session)
    _register(
        database,
        "reg-demo-1",
        cell_id="cell-demo",
        session_id=session,
        profile_alias="max-a",
        generation=binding.generation,
        seat_pid=SEAT_PID,
        state="active",
        project_key="demo",
    )
    port = ProcessPort()
    # cmux re-minted every UUID: the bound surface is gone, and the live
    # seat's claude root sits under the shell of a new surface.
    port.workspaces = {NEW.workspace_uuid: {NEW.surface_uuid: [SEAT_PID]}}
    probed: list[str] = []

    def probe(session_id: str) -> ProcessCandidate | None:
        probed.append(session_id)
        return _root(session_id) if session_id == session else None

    # The probe and the process table are constructor seams (M10).
    reconciler = surfaces_tests.reconciler(
        surface_bindings, port, root_probe=probe, processes=lambda: ()
    )

    report = asyncio.run(reconciler.reconcile())

    assert probed == [session]
    assert report.followed == (binding.binding_id,)
    assert report.replaced == () and report.lost == ()
    after = surface_bindings.get(binding.binding_id)
    assert (after.state, after.ref, after.generation, after.session_id) == (
        "active",
        NEW,
        binding.generation,
        session,
    )
    # No duplicate ``--resume`` of the running session.
    assert port.created == []
    assert "cmux_binding.surface_followed" in surfaces_tests.event_types(database)


def test_b_a_different_session_on_the_same_seat_inherits_no_trust(
    database: Database, surface_bindings: CmuxSurfaceBindings
) -> None:
    """The cell's binding now names session B. Session A's registration
    still names the same seat pid -- and the probe even reports B live at
    that pid -- but B never registered at this generation, so nothing is
    carried. B is RUNNING, though, so it is never relaunched either: the
    binding is recorded lost as ``live_seat_unproven`` (INFRA-577 I1)."""

    old_session = surfaces_tests.SESSION
    new_session = surfaces_tests.SESSION_2
    binding = _confirmed_demo_seat(database, surface_bindings, session_id=new_session)
    _register(
        database,
        "reg-demo-a",
        cell_id="cell-demo",
        session_id=old_session,
        profile_alias="max-a",
        generation=binding.generation,
        seat_pid=SEAT_PID,
        state="active",
        project_key="demo",
    )
    port = ProcessPort()
    port.workspaces = {NEW.workspace_uuid: {NEW.surface_uuid: [SEAT_PID]}}
    port.next_refs = [surfaces_tests.FRESH]
    launch = surfaces_tests.FakeChannelLaunch(config=Path("/state/c.json"))
    reconciler = surfaces_tests.reconciler(
        surface_bindings,
        port,
        root_probe=lambda session_id: _root(session_id),
        channel_launch=launch,
    )

    report = asyncio.run(reconciler.reconcile())

    assert report.followed == () and report.kept_live == (), report
    assert report.lost == (binding.binding_id,)
    after = surface_bindings.get(binding.binding_id)
    assert (after.state, after.ref) == ("lost", surfaces_tests.LEAD)
    assert _lost_reason(database, binding.binding_id) == LIVE_SEAT_UNPROVEN
    # No duplicate ``--resume`` and no channel config regenerated.
    assert port.created == [] and launch.generated == []
    assert "cmux_binding.surface_followed" not in surfaces_tests.event_types(database)


def test_b_a_live_root_that_is_not_the_registered_seat_is_lost_not_relaunched(
    database: Database, surface_bindings: CmuxSurfaceBindings
) -> None:
    session = surfaces_tests.SESSION
    binding = _confirmed_demo_seat(database, surface_bindings, session_id=session)
    _register(
        database,
        "reg-demo-1",
        cell_id="cell-demo",
        session_id=session,
        profile_alias="max-a",
        generation=binding.generation,
        seat_pid=63054,
        state="active",
        project_key="demo",
    )
    port = ProcessPort()
    port.workspaces = {NEW.workspace_uuid: {NEW.surface_uuid: [SEAT_PID]}}
    port.next_refs = [surfaces_tests.FRESH]
    launch = surfaces_tests.FakeChannelLaunch(config=Path("/state/c.json"))
    reconciler = surfaces_tests.reconciler(
        surface_bindings,
        port,
        root_probe=lambda session_id: _root(session_id),
        channel_launch=launch,
    )

    report = asyncio.run(reconciler.reconcile())

    assert report.followed == () and report.kept_live == ()
    assert report.lost == (binding.binding_id,)
    # INFRA-577 I1: the running session is never relaunched.
    assert port.created == [] and launch.generated == []
    after = surface_bindings.get(binding.binding_id)
    assert (after.state, after.ref) == ("lost", surfaces_tests.LEAD)
    assert _lost_reason(database, binding.binding_id) == LIVE_SEAT_UNPROVEN


def test_a_live_seat_cmux_cannot_attribute_is_kept_not_relaunched(
    database: Database, surface_bindings: CmuxSurfaceBindings
) -> None:
    session = surfaces_tests.SESSION
    binding = _confirmed_demo_seat(database, surface_bindings, session_id=session)
    _register(
        database,
        "reg-demo-1",
        cell_id="cell-demo",
        session_id=session,
        profile_alias="max-a",
        generation=binding.generation,
        seat_pid=SEAT_PID,
        state="active",
        project_key="demo",
    )
    port = ProcessPort()
    port.workspaces = {NEW.workspace_uuid: {NEW.surface_uuid: [4242]}}
    reconciler = surfaces_tests.reconciler(
        surface_bindings, port, root_probe=lambda session_id: _root(session_id)
    )

    report = asyncio.run(reconciler.reconcile())

    assert report.kept_live == (binding.binding_id,)
    assert port.created == []
    assert surface_bindings.get(binding.binding_id).state == "active"
    # INFRA-577 I2: journaled, and ``board`` fences it until cleared.
    assert UNATTRIBUTED_EVENT in surfaces_tests.event_types(database)
    [fence] = [
        fence
        for fence in _seat_binding_fences(database, "demo")
        if fence.kind == "seat_surface_unattributed"
    ]
    assert fence.identity == binding.binding_id
    assert fence.clear == (
        f"hermes-orchestrator restore-channel --project demo --session {session}"
    )


# -- (d): the no-respawn relink of a live Reviewer seat --------------------


class ReviewerSeat:
    """A live Reviewer seat whose gen-3 binding a restart left stale:
    no ``project_cells`` row, an active worker binding, classic evidence,
    and the hub's prior (now closed) registration of pid 1001."""

    def __init__(self, database: Database, tmp_path: Path) -> None:
        self.database = database
        self.bindings = CmuxSurfaceBindings(
            database=database, events=EventStore(database), now=lambda: NOW
        )
        self.fixture = Fixture(database, self.bindings, tmp_path, REVIEWER)
        # The seat's own claude root; cmux re-minted its surface.
        self.fixture.port.workspaces = {
            NEW.workspace_uuid: {NEW.surface_uuid: [SEAT_PID]}
        }
        binding = self.bindings.bind_lead(
            project_key=PROJECT,
            cell_id=REVIEWER_CELL,
            session_id=REVIEWER_SESSION,
            profile_alias="max-d",
            ref=OLD,
            lane_role="review",
        )
        self.binding_id = binding.binding_id
        with database.transaction() as connection:
            connection.execute(
                "UPDATE cmux_surface_bindings SET generation = 3, state = 'stale' "
                "WHERE binding_id = ?",
                (self.binding_id,),
            )
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) VALUES "
                "('worker-reviewer', ?, 3, ?, 'max-d', 'active', ?)",
                (REVIEWER_CELL, REVIEWER_SESSION, NOW.isoformat()),
            )
        self.bindings.record_classic(self.binding_id, REVIEWER_SESSION)

    def register_prior(
        self,
        *,
        session_id: str = REVIEWER_SESSION,
        seat_pid=SEAT_PID,
        connected_at: str | None = None,
    ):
        _register(
            self.database,
            "reg-reviewer-prior",
            cell_id=REVIEWER_CELL,
            session_id=session_id,
            profile_alias="max-d",
            generation=3,
            seat_pid=seat_pid,
            connected_at=connected_at,
        )

    def reregistering_sleep(self):
        """The seat's own sidecar retries and lands while restore-channel
        waits (the hub accepts it now the gen-3 binding is active)."""

        calls: list[float] = []

        async def _sleep(seconds: float) -> None:
            calls.append(seconds)
            if len(calls) == 1:
                _register(
                    self.database,
                    "reg-reviewer-again",
                    cell_id=REVIEWER_CELL,
                    session_id=REVIEWER_SESSION,
                    profile_alias="max-d",
                    generation=3,
                    seat_pid=SEAT_PID,
                    state="active",
                    connected_at=(NOW + timedelta(seconds=5)).isoformat(),
                )

        return _sleep, calls


def test_d_relink_rebinds_a_live_reviewer_seat_without_a_respawn(
    database: Database, tmp_path: Path
) -> None:
    seat = ReviewerSeat(database, tmp_path)
    seat.register_prior()
    sleep, _calls = seat.reregistering_sleep()
    operation = seat.fixture.operation(sleep=sleep)

    report = asyncio.run(operation.relink(seat.binding_id, wait_seconds=10))

    assert isinstance(report, ChannelRelinked)
    assert report.registered and report.registration_id == "reg-reviewer-again"
    assert (report.lane_role, report.generation, report.seat_pid) == (
        "review",
        3,
        SEAT_PID,
    )
    assert report.as_payload()["respawned"] is False
    after = seat.bindings.get(seat.binding_id)
    assert (after.state, after.ref, after.generation) == ("active", NEW, 3)
    assert seat.fixture.port.respawn_calls == []
    [row] = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ?", (RELINKED_EVENT,)
    ).fetchall()
    payload = json.loads(row["payload_json"])
    assert (payload["previous_state"], payload["registration_id"]) == (
        "stale",
        "reg-reviewer-prior",
    )
    assert (payload["previous_workspace_uuid"], payload["seat_pid"]) == (
        OLD.workspace_uuid,
        SEAT_PID,
    )


def test_d_relink_refuses_an_unproven_seat_pid_with_zero_writes(
    database: Database, tmp_path: Path
) -> None:
    seat = ReviewerSeat(database, tmp_path)
    # The registration the hub accepted named another process as the seat.
    seat.register_prior(seat_pid=63054)
    before = _snapshot(database)

    with pytest.raises(RestoreChannelRefused) as refused:
        asyncio.run(seat.fixture.operation().relink(seat.binding_id, wait_seconds=1))

    assert refused.value.reason == "seat_unconfirmed"
    # INFRA-577 I3: start-lane leaves a LIVE Reviewer seat alone, so the
    # clear quits exactly the live process first, then seats the lane.
    clear = str(refused.value.clear)
    assert "`kill 1001`" in clear and "ps -o lstart=,command= -p 1001" in clear
    assert clear.endswith(
        "then `hermes-orchestrator start-lane --project agent-orchestration "
        "--lane review`"
    )
    assert _snapshot(database) == before
    assert seat.fixture.port.respawn_calls == []


def test_d_relink_never_carries_another_sessions_registration(
    database: Database, tmp_path: Path
) -> None:
    seat = ReviewerSeat(database, tmp_path)
    # Only a DIFFERENT session ever registered from this seat pid.
    seat.register_prior(session_id=OTHER_SESSION)
    before = _snapshot(database)

    with pytest.raises(RestoreChannelRefused) as refused:
        asyncio.run(seat.fixture.operation().relink(seat.binding_id, wait_seconds=1))

    assert refused.value.reason == "seat_unconfirmed"
    assert _snapshot(database) == before


def test_d_bindings_relink_refuses_a_mismatched_pid_inside_the_transaction(
    database: Database, tmp_path: Path
) -> None:
    seat = ReviewerSeat(database, tmp_path)
    seat.register_prior()
    before = _snapshot(database)

    with pytest.raises(CmuxBindingConflict):
        seat.bindings.relink_live_seat(
            seat.binding_id, NEW, seat_pid=4242, reason="test"
        )

    assert _snapshot(database) == before


def test_d_a_relink_replay_is_a_no_op(database: Database, tmp_path: Path) -> None:
    seat = ReviewerSeat(database, tmp_path)
    seat.register_prior()

    async def _no_sleep(_seconds: float) -> None:
        return None

    # First relink: bound, but the sidecar has not re-registered yet.
    first = asyncio.run(
        seat.fixture.operation(sleep=_no_sleep).relink(seat.binding_id, wait_seconds=2)
    )
    assert isinstance(first, ChannelRelinked) and not first.registered
    after_first = _snapshot(database)

    # A rerun -- both the relink itself and the ``restore-channel`` path
    # an active binding takes -- waits on the SAME relink; no respawn,
    # no second relink event, no binding write.
    again = asyncio.run(
        seat.fixture.operation(sleep=_no_sleep).relink(seat.binding_id, wait_seconds=2)
    )
    rerun = asyncio.run(
        seat.fixture.operation(sleep=_no_sleep).run(REVIEWER_CELL, wait_seconds=2)
    )
    for report in (again, rerun):
        assert isinstance(report, ChannelRelinked)
        assert report.replay and not report.registered
    assert _snapshot(database) == after_first
    assert seat.fixture.port.respawn_calls == []

    # Once the seat registers, a rerun is simply already active.
    sleep, _calls = seat.reregistering_sleep()
    asyncio.run(sleep(0))
    settled = asyncio.run(seat.fixture.operation().run(REVIEWER_CELL, wait_seconds=2))
    assert isinstance(settled, ChannelAlreadyActive)
    assert settled.registration_id == "reg-reviewer-again"
    replayed = asyncio.run(
        seat.fixture.operation().relink(seat.binding_id, wait_seconds=2)
    )
    assert isinstance(replayed, ChannelAlreadyActive)
    assert seat.fixture.port.respawn_calls == []
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?", (RELINKED_EVENT,)
        )
        == 1
    )


# -- (c)/(e): the CLI ----------------------------------------------------


def _insert_lead(
    database: Database,
    binding_id: str,
    *,
    session_id: str,
    state: str,
    generation: int = 3,
    ref: CmuxSurfaceRef = OLD,
    project_key: str = "demo",
    cell_id: str = "reviewer-seat:demo",
    lane_role: str = "review",
    profile_alias: str = "max-d",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, project_key, "
            "cell_id, lane_role, session_id, profile_alias, workspace_uuid, "
            "surface_uuid, generation, state, created_at, updated_at) VALUES "
            "(?, 'lead', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                binding_id,
                project_key,
                cell_id,
                lane_role,
                session_id,
                profile_alias,
                ref.workspace_uuid,
                ref.surface_uuid,
                generation,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _seed_reviewer_rows(database: Database, *, state: str, bound_session: str) -> None:
    _insert_lead(database, "sb-reviewer-3", session_id=bound_session, state=state)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) VALUES "
            "('worker-reviewer', 'reviewer-seat:demo', 3, ?, 'max-d', "
            "'active', ?)",
            (REVIEWER_SESSION, NOW.isoformat()),
        )


def _seed_cli_reviewer(state_dir: Path, *, state: str, bound_session: str) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        _seed_reviewer_rows(database, state=state, bound_session=bound_session)
    finally:
        database.close()


@pytest.mark.parametrize(
    ("bound_session", "clear"),
    [
        (
            REVIEWER_SESSION,
            "hermes-orchestrator restore-channel --project demo "
            f"--session {REVIEWER_SESSION}",
        ),
        (
            OTHER_SESSION,
            f"if session {REVIEWER_SESSION} still runs, quit it first "
            f"(`pgrep -fl -- {REVIEWER_SESSION}`, then `kill <pid>`); then "
            "hermes-orchestrator start-lane --project demo --lane review",
        ),
    ],
)
def test_c_board_lists_a_lost_reviewer_binding_with_its_clear(
    configured_repo: tuple[Path, Path],
    bound_session: str,
    clear: str,
) -> None:
    _repo, state_dir = configured_repo
    state_dir.mkdir(parents=True, exist_ok=True)
    Database.open(state_dir / "state.db").close()
    _seed_cli_reviewer(state_dir, state="lost", bound_session=bound_session)
    arguments = cli_tests.base_arguments(configured_repo)

    result = cli_tests.invoke([*arguments, "board", "--project", "demo", "--json"])
    assert result.exit_code == 0, result.output
    [board] = json.loads(result.stdout)
    [fence] = [f for f in board["fences"] if f["kind"] == "seat_binding_lost"]
    assert fence["identity"] == "sb-reviewer-3"
    assert "reviewer seat reviewer-seat:demo" in fence["detail"]
    assert f"session {REVIEWER_SESSION}" in fence["detail"]
    assert "generation 3 is lost" in fence["detail"]
    assert fence["clear"] == clear

    text = cli_tests.invoke([*arguments, "board", "--project", "demo"])
    assert text.exit_code == 0, text.output
    assert "FENCE seat_binding_lost sb-reviewer- reviewer seat" in text.stdout
    assert f"-> {clear}" in text.stdout


def test_c_board_shows_no_fence_for_an_active_reviewer_binding(
    configured_repo: tuple[Path, Path],
) -> None:
    _repo, state_dir = configured_repo
    state_dir.mkdir(parents=True, exist_ok=True)
    Database.open(state_dir / "state.db").close()
    _seed_cli_reviewer(state_dir, state="active", bound_session=REVIEWER_SESSION)

    result = cli_tests.invoke(
        [
            *cli_tests.base_arguments(configured_repo),
            "board",
            "--project",
            "demo",
            "--json",
        ]
    )
    assert result.exit_code == 0, result.output
    [board] = json.loads(result.stdout)
    assert [f for f in board["fences"] if f["kind"] == "seat_binding_lost"] == []


def test_e_restore_channel_relinks_a_reviewer_seat_instead_of_no_active_lead(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root, state_dir = configured_repo
    cli_tests._write_cmux_config(repo_root)
    cli_tests._write_profiles_config(repo_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    Database.open(state_dir / "state.db").close()
    _seed_cli_reviewer(state_dir, state="stale", bound_session=REVIEWER_SESSION)
    relinked: list[tuple[str, int]] = []

    class _Relinking:
        async def relink(self, binding_id: str, *, wait_seconds: int) -> Any:
            relinked.append((binding_id, wait_seconds))
            return ChannelRelinked(
                cell_id="reviewer-seat:demo",
                session_id=REVIEWER_SESSION,
                binding_id=binding_id,
                lane_role="review",
                generation=3,
                seat_pid=SEAT_PID,
                previous_state="stale",
                workspace_uuid=NEW.workspace_uuid,
                surface_uuid=NEW.surface_uuid,
                registration_id="reg-reviewer-again",
            )

        async def run(self, cell_id: str, *, wait_seconds: int) -> Any:
            raise AssertionError("a stale binding is relinked, never restored")

    monkeypatch.setattr(cli, "_compose_restore_channel", lambda *a, **k: _Relinking())
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/node")

    result = cli_tests.invoke(
        [
            *cli_tests.base_arguments(configured_repo),
            "restore-channel",
            "--project",
            "demo",
            "--session",
            REVIEWER_SESSION,
            "--json",
        ]
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload.get("error") != "no_active_lead"
    assert payload["relinked"] is True and payload["respawned"] is False
    assert payload["registered"] is True
    assert [binding_id for binding_id, _wait in relinked] == ["sb-reviewer-3"]


# -- review fixes (I1-I5, M8, M10) -----------------------------------------


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.mark.parametrize(
    "variant",
    [
        "ambiguous",
        "no_classic",
        "no_seat_pid",
        "nested",
        "started_after_registering",
    ],
)
def test_b_a_running_but_unproven_seat_is_lost_never_relaunched(
    database: Database, surface_bindings: CmuxSurfaceBindings, variant: str
) -> None:
    """I1: the session IS running but cannot be proven to be the confirmed
    seat. A relaunch would be a duplicate ``--resume``; it is recorded
    lost as ``live_seat_unproven`` with no channel config regenerated."""

    session = surfaces_tests.SESSION
    surfaces_tests.seed_cell(database)
    binding = _confirmed_demo_seat(database, surface_bindings, session_id=session)
    if variant == "no_classic":
        database.execute("DELETE FROM cmux_classic_seats")
    _register(
        database,
        "reg-demo-1",
        cell_id="cell-demo",
        session_id=session,
        profile_alias="max-a",
        generation=binding.generation,
        seat_pid=None if variant == "no_seat_pid" else SEAT_PID,
        state="active",
        project_key="demo",
    )
    root: object = _root(session)
    table: tuple[ProcessCandidate, ...] = ()
    if variant == "ambiguous":
        root = True
    elif variant == "nested":
        # ``claude -p --resume <id>`` from another claude's Bash tool.
        outer = ProcessCandidate(
            pid=500, ppid=1, argv=("claude",), create_time=1.0, cwd="/repos/demo"
        )
        root = _root(session, ppid=500)
        table = (outer, root)  # type: ignore[assignment]
    elif variant == "started_after_registering":
        # Pid reuse: the pid matches, but this process started after the
        # registration it would carry was accepted (M8).
        root = _root(session, create_time=NOW.timestamp())
    port = ProcessPort()
    port.workspaces = {NEW.workspace_uuid: {NEW.surface_uuid: [SEAT_PID]}}
    port.next_refs = [surfaces_tests.FRESH]
    launch = surfaces_tests.FakeChannelLaunch(config=Path("/state/c.json"))
    reconciler = surfaces_tests.reconciler(
        surface_bindings,
        port,
        root_probe=lambda _session_id: root,
        processes=lambda: table,
        channel_launch=launch,
    )

    report = asyncio.run(reconciler.reconcile())

    assert report.lost == (binding.binding_id,), report
    assert report.followed == () and report.kept_live == ()
    assert port.created == [] and launch.generated == []
    after = surface_bindings.get(binding.binding_id)
    assert (after.state, after.ref) == ("lost", surfaces_tests.LEAD)
    assert _lost_reason(database, binding.binding_id) == LIVE_SEAT_UNPROVEN


def test_b_a_seat_whose_session_is_not_running_takes_the_ordinary_recovery(
    database: Database, surface_bindings: CmuxSurfaceBindings
) -> None:
    session = surfaces_tests.SESSION
    binding = _confirmed_demo_seat(database, surface_bindings, session_id=session)
    _register(
        database,
        "reg-demo-1",
        cell_id="cell-demo",
        session_id=session,
        profile_alias="max-a",
        generation=binding.generation,
        seat_pid=SEAT_PID,
        state="active",
        project_key="demo",
    )
    port = ProcessPort()
    port.next_refs = [surfaces_tests.FRESH]
    reconciler = surfaces_tests.reconciler(
        surface_bindings, port, root_probe=lambda _session_id: None
    )

    report = asyncio.run(reconciler.reconcile())

    assert report.followed == () and report.kept_live == ()
    # The ordinary restart recovery relaunches a session that is gone.
    assert len(port.created) == 1
    assert _lost_reason(database, binding.binding_id) != LIVE_SEAT_UNPROVEN


def test_a_a_surface_another_binding_holds_is_journaled_unattributed(
    database: Database, surface_bindings: CmuxSurfaceBindings
) -> None:
    session = surfaces_tests.SESSION
    binding = _confirmed_demo_seat(database, surface_bindings, session_id=session)
    _register(
        database,
        "reg-demo-1",
        cell_id="cell-demo",
        session_id=session,
        profile_alias="max-a",
        generation=binding.generation,
        seat_pid=SEAT_PID,
        state="active",
        project_key="demo",
    )
    # Another seat's active binding already names the surface cmux
    # attributes this seat's root to.
    surface_bindings.bind_lead(
        project_key="demo",
        cell_id="cell-other",
        session_id=surfaces_tests.SESSION_2,
        profile_alias="max-a",
        ref=NEW,
    )
    port = ProcessPort()
    port.live = {NEW}
    port.workspaces = {NEW.workspace_uuid: {NEW.surface_uuid: [SEAT_PID]}}
    reconciler = surfaces_tests.reconciler(
        surface_bindings, port, root_probe=lambda session_id: _root(session_id)
    )

    report = asyncio.run(reconciler.reconcile())

    assert report.kept_live == (binding.binding_id,)
    after = surface_bindings.get(binding.binding_id)
    assert (after.state, after.ref) == ("active", surfaces_tests.LEAD)
    assert port.created == []
    [row] = unattributed_live_bindings(database)
    assert row["binding_id"] == binding.binding_id
    assert NEW.surface_uuid in json.loads(row["payload_json"])["detail"]


def test_a_the_bound_surface_seen_alive_again_settles_the_unattributed_mark(
    database: Database, surface_bindings: CmuxSurfaceBindings
) -> None:
    binding = _confirmed_demo_seat(
        database, surface_bindings, session_id=surfaces_tests.SESSION
    )
    surface_bindings.note_surface_unattributed(
        binding.binding_id, reason="restart_live_seat_unattributed", detail="gone"
    )
    assert [row["binding_id"] for row in unattributed_live_bindings(database)] == [
        binding.binding_id
    ]
    port = ProcessPort()
    port.live = {surfaces_tests.LEAD}
    reconciler = surfaces_tests.reconciler(surface_bindings, port)

    asyncio.run(reconciler.reconcile())

    assert unattributed_live_bindings(database) == ()
    assert "cmux_binding.surface_attributed" in surfaces_tests.event_types(database)
    assert [
        fence
        for fence in _seat_binding_fences(database, "demo")
        if fence.kind == "seat_surface_unattributed"
    ] == []


def test_e_restore_channel_points_an_unattributed_live_seat_at_its_surface(
    database: Database, tmp_path: Path
) -> None:
    """I2: the registration is still active, so ``run`` used to answer
    ``already_active`` and leave the binding on the gone surface; it now
    follows the seat's surface first. Nothing is respawned."""

    seat = ReviewerSeat(database, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE cmux_surface_bindings SET state = 'active' WHERE binding_id = ?",
            (seat.binding_id,),
        )
    _register(
        database,
        "reg-reviewer-live",
        cell_id=REVIEWER_CELL,
        session_id=REVIEWER_SESSION,
        profile_alias="max-d",
        generation=3,
        seat_pid=SEAT_PID,
        state="active",
    )
    seat.bindings.note_surface_unattributed(
        seat.binding_id, reason="restart_live_seat_unattributed", detail="gone"
    )
    assert [
        fence.identity
        for fence in _seat_binding_fences(database, PROJECT)
        if fence.kind == "seat_surface_unattributed"
    ] == [seat.binding_id]

    report = asyncio.run(seat.fixture.operation().run(REVIEWER_CELL, wait_seconds=1))

    assert isinstance(report, ChannelAlreadyActive)
    assert report.registration_id == "reg-reviewer-live"
    assert report.followed_surface_uuid == NEW.surface_uuid
    assert report.as_payload()["followed_surface_uuid"] == NEW.surface_uuid
    after = seat.bindings.get(seat.binding_id)
    assert (after.state, after.ref, after.generation) == ("active", NEW, 3)
    assert unattributed_live_bindings(database) == ()
    assert [
        fence
        for fence in _seat_binding_fences(database, PROJECT)
        if fence.kind == "seat_surface_unattributed"
    ] == []
    assert seat.fixture.port.respawn_calls == []


def test_d_relink_refuses_a_reviewer_seat_that_now_names_another_session(
    database: Database, tmp_path: Path
) -> None:
    """I5: the cell's ownership is re-proven inside the relink's own
    transaction (a Reviewer seat's active worker binding)."""

    seat = ReviewerSeat(database, tmp_path)
    seat.register_prior()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET session_id = ? "
            "WHERE binding_id = 'worker-reviewer'",
            (OTHER_SESSION,),
        )
    before = _snapshot(database)

    with pytest.raises(CmuxBindingConflict, match="no longer names"):
        seat.bindings.relink_live_seat(
            seat.binding_id, NEW, seat_pid=SEAT_PID, reason="test"
        )

    assert _snapshot(database) == before


def _stale_builder(database: Database, bindings: CmuxSurfaceBindings) -> Any:
    """The demo Builder cell's confirmed gen-N seat, left ``stale`` by a
    restart, with its prior (closed) registration of pid 1001."""

    surfaces_tests.seed_cell(database)
    binding = _confirmed_demo_seat(
        database, bindings, session_id=surfaces_tests.SESSION
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE cmux_surface_bindings SET state = 'stale' WHERE binding_id = ?",
            (binding.binding_id,),
        )
    _register(
        database,
        "reg-builder-prior",
        cell_id="cell-demo",
        session_id=surfaces_tests.SESSION,
        profile_alias="max-a",
        generation=binding.generation,
        seat_pid=SEAT_PID,
        project_key="demo",
    )
    return binding


def test_d_relink_refuses_a_builder_cell_rotated_to_another_session(
    database: Database, surface_bindings: CmuxSurfaceBindings
) -> None:
    binding = _stale_builder(database, surface_bindings)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET session_id = ? WHERE cell_id = 'cell-demo'",
            (surfaces_tests.SESSION_2,),
        )
    before = _snapshot(database)

    with pytest.raises(CmuxBindingConflict, match="no longer names"):
        surface_bindings.relink_live_seat(
            binding.binding_id, NEW, seat_pid=SEAT_PID, reason="test"
        )

    assert _snapshot(database) == before


def test_d_a_builder_relink_carries_its_trust_anchor_to_the_new_surface(
    database: Database, surface_bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """M2: the seat's active anchor is re-minted at the relinked surface in
    the same transaction (``restore_lead``'s carry)."""

    binding = _stale_builder(database, surface_bindings)
    surfaces_tests.capture_trust_anchor(
        database, surfaces_tests.trust_package(tmp_path)
    )

    relinked = surface_bindings.relink_live_seat(
        binding.binding_id, NEW, seat_pid=SEAT_PID, reason="test", seat_started=1.0
    )

    assert (relinked.state, relinked.ref) == ("active", NEW)
    [anchor] = database.execute(
        "SELECT workspace_uuid, surface_uuid, session_id FROM channel_trust_anchors "
        "WHERE state = 'active' AND cell_id = 'cell-demo'"
    ).fetchall()
    assert (anchor["workspace_uuid"], anchor["surface_uuid"]) == (
        NEW.workspace_uuid,
        NEW.surface_uuid,
    )
    assert anchor["session_id"] == surfaces_tests.SESSION


@pytest.mark.parametrize("competitor", ["rotation", "relink"])
def test_d_a_competing_write_on_another_connection_refuses_the_relink(
    database: Database, tmp_path: Path, competitor: str
) -> None:
    """I5 / M10: a rotation of the seat, or another relink, commits on a
    SECOND connection after the relink's preflight read the binding and
    while it reads cmux. The relink's own transaction refuses; the
    competitor's write stands and nothing of the relink is written."""

    seat = ReviewerSeat(database, tmp_path)
    seat.register_prior()
    other = Database.open(tmp_path / "state.db")
    port = seat.fixture.port
    reads = port.workspace_processes
    raced: list[str] = []

    async def racing_reads(workspace_uuid: str) -> Any:
        if not raced:
            raced.append(workspace_uuid)
            if competitor == "rotation":
                with other.transaction() as connection:
                    connection.execute(
                        "UPDATE worker_bindings SET session_id = ? "
                        "WHERE binding_id = 'worker-reviewer'",
                        (OTHER_SESSION,),
                    )
            else:
                CmuxSurfaceBindings(
                    database=other, events=EventStore(other), now=lambda: NOW
                ).relink_live_seat(
                    seat.binding_id,
                    surfaces_tests.THIRD,
                    seat_pid=SEAT_PID,
                    reason="competitor",
                )
        return await reads(workspace_uuid)

    port.workspace_processes = racing_reads  # type: ignore[method-assign]
    try:
        with pytest.raises(RestoreChannelRefused) as refused:
            asyncio.run(
                seat.fixture.operation().relink(seat.binding_id, wait_seconds=1)
            )
    finally:
        other.close()

    assert raced
    assert refused.value.reason == "binding_changed"
    after = seat.bindings.get(seat.binding_id)
    relinks = database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = ?", (RELINKED_EVENT,)
    )
    if competitor == "rotation":
        assert (after.state, after.ref) == ("stale", OLD)
        assert relinks == 0
    else:
        assert (after.state, after.ref) == ("active", surfaces_tests.THIRD)
        assert relinks == 1
    assert port.respawn_calls == []


def test_d_relink_refuses_a_seat_that_started_after_its_registration(
    database: Database, tmp_path: Path
) -> None:
    """M8: the recorded pid matches, but the live process started after
    the registration was accepted, so it cannot be the recorded seat."""

    seat = ReviewerSeat(database, tmp_path)
    seat.register_prior(connected_at=(NOW - timedelta(hours=1)).isoformat())
    before = _snapshot(database)

    with pytest.raises(RestoreChannelRefused) as refused:
        asyncio.run(seat.fixture.operation().relink(seat.binding_id, wait_seconds=1))

    assert refused.value.reason == "seat_unconfirmed"
    assert "registered" in refused.value.detail
    assert _snapshot(database) == before


@pytest.mark.parametrize("ender", ["deadline", "refusal", "blocked"])
def test_d_a_pending_relink_is_waited_on_only_within_its_bound(
    database: Database, tmp_path: Path, ender: str
) -> None:
    """I4: a rerun waits on a relink that has not re-registered only
    until RELINK_PENDING_SECONDS pass, or a refusal or ``channel.blocked``
    receipt for the seat lands after it."""

    from hermes_orchestrator.channel_restore import RELINK_PENDING_SECONDS

    seat = ReviewerSeat(database, tmp_path)
    seat.register_prior()
    first = asyncio.run(
        seat.fixture.operation(sleep=_no_sleep).relink(seat.binding_id, wait_seconds=2)
    )
    assert isinstance(first, ChannelRelinked) and not first.registered
    binding = seat.bindings.get(seat.binding_id)
    root = seat.fixture.seat_process()
    within = NOW + timedelta(seconds=RELINK_PENDING_SECONDS - 1)
    assert (
        seat.fixture.operation(now=lambda: within)._pending_relink(binding, root)
        is not None
    )

    now = None
    if ender == "deadline":
        late = NOW + timedelta(seconds=RELINK_PENDING_SECONDS + 1)
        now = lambda: late  # noqa: E731
    elif ender == "refusal":
        with database.transaction() as connection:
            EventStore(database).append(
                connection,
                EventInput(
                    event_type="channel_restore.refused",
                    aggregate_type="project_cell",
                    aggregate_id=REVIEWER_CELL,
                    payload={"reason": "seat_not_alive"},
                    occurred_at=(NOW + timedelta(seconds=5)).isoformat(),
                ),
            )
    else:
        stamp = (NOW + timedelta(seconds=5)).isoformat()
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO control_operations(operation_id, schema_version, "
                "kind, project_key, cell_id, session_id, dedup_key, result_json, "
                "reason, state, created_at, updated_at) VALUES ('op-blocked', 1, "
                "'channel.blocked', ?, ?, ?, 'channel.blocked:x', '{}', NULL, "
                "'published', ?, ?)",
                (PROJECT, REVIEWER_CELL, REVIEWER_SESSION, stamp, stamp),
            )

    assert seat.fixture.operation(now=now)._pending_relink(binding, root) is None


def test_c_a_reviewer_lost_as_live_seat_unproven_is_cleared_by_its_lane(
    database: Database,
) -> None:
    """I3: a relink cannot prove this seat, so the board names quitting
    the running session and seating the lane -- never restore-channel."""

    _seed_reviewer_rows(database, state="lost", bound_session=REVIEWER_SESSION)
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="cmux_binding.lost",
                aggregate_type="cmux_binding",
                aggregate_id="sb-reviewer-3",
                payload={"reason": LIVE_SEAT_UNPROVEN},
            ),
        )

    [fence] = [
        fence
        for fence in _seat_binding_fences(database, "demo")
        if fence.kind == "seat_binding_lost"
    ]
    assert f"({LIVE_SEAT_UNPROVEN})" in fence.detail
    assert fence.clear == (
        f"if session {REVIEWER_SESSION} still runs, quit it first "
        f"(`pgrep -fl -- {REVIEWER_SESSION}`, then `kill <pid>`); then "
        "hermes-orchestrator start-lane --project demo --lane review"
    )


def test_e_relink_candidate_picks_the_generation_the_sidecar_registered(
    database: Database,
) -> None:
    """M10, the PR2 incident shape: the gen-3 binding went stale, a
    restart minted a gen-4 binding that was lost, and the running seat's
    newest registration is still at gen 3."""

    _insert_lead(database, "sb-3", session_id=REVIEWER_SESSION, state="stale")
    _insert_lead(
        database,
        "sb-4",
        session_id=REVIEWER_SESSION,
        state="lost",
        generation=4,
        ref=surfaces_tests.FRESH,
    )
    for registration_id, minutes in (("reg-a", 50), ("reg-b", 20)):
        _register(
            database,
            registration_id,
            cell_id="reviewer-seat:demo",
            session_id=REVIEWER_SESSION,
            profile_alias="max-d",
            generation=3,
            seat_pid=22778,
            project_key="demo",
            connected_at=(NOW - timedelta(minutes=minutes)).isoformat(),
        )

    def candidate() -> str | None:
        return cli._relink_candidate(
            database, project_key="demo", session_id=REVIEWER_SESSION
        )

    assert candidate() == "sb-3"
    # With no registration at all, the newest binding is the candidate
    # (the relink's own proof then refuses it with a typed clear).
    database.execute("DELETE FROM channel_registrations")
    assert candidate() == "sb-4"
    # Anything else holding the cell leaves nothing to relink.
    _insert_lead(
        database, "sb-5", session_id=OTHER_SESSION, state="active", generation=5
    )
    assert candidate() is None


def test_e_restore_channel_cli_relinks_a_live_reviewer_seat_end_to_end(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """M10: the real ``restore-channel`` composition -- only cmux, the
    process probe, the Keychain and ``node`` are seams."""

    import time
    from datetime import UTC, datetime

    repo_root, state_dir = configured_repo
    cli_tests._write_cmux_config(repo_root)
    cli_tests._write_profiles_config(repo_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    seat_pid = 999_999
    try:
        _seed_reviewer_rows(database, state="stale", bound_session=REVIEWER_SESSION)
        CmuxSurfaceBindings(
            database=database, events=EventStore(database)
        ).record_classic("sb-reviewer-3", REVIEWER_SESSION)
        _register(
            database,
            "reg-reviewer-prior",
            cell_id="reviewer-seat:demo",
            session_id=REVIEWER_SESSION,
            profile_alias="max-d",
            generation=3,
            seat_pid=seat_pid,
            project_key="demo",
            connected_at=(datetime.now(UTC) - timedelta(minutes=30)).isoformat(),
        )
    finally:
        database.close()
    root = ProcessCandidate(
        pid=seat_pid,
        ppid=1,
        argv=("claude", "--resume", REVIEWER_SESSION),
        create_time=time.time() - 3600,
        cwd=str(repo_root),
    )
    port = ProcessPort()
    port.workspaces = {NEW.workspace_uuid: {NEW.surface_uuid: [seat_pid]}}
    monkeypatch.setattr(
        "hermes_orchestrator.cli.CmuxCliAdapter", lambda *a, **k: port
    )
    monkeypatch.setattr(
        "hermes_orchestrator.lead_restart.default_root_probe",
        lambda session_id: root if session_id == REVIEWER_SESSION else None,
    )
    monkeypatch.setattr(cli, "Keychain", lambda *a, **k: object())
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(
        "hermes_orchestrator.channel_restore.RELINK_POLL_SECONDS", 0.01
    )

    result = cli_tests.invoke(
        [
            *cli_tests.base_arguments(configured_repo),
            "restore-channel",
            "--project",
            "demo",
            "--session",
            REVIEWER_SESSION,
            "--wait-seconds",
            "0",
            "--json",
        ]
    )

    # 3: relinked, but the seat's sidecar has not re-registered yet.
    assert result.exit_code == 3, result.output
    payload = json.loads(result.stdout)
    assert payload["relinked"] is True and payload["respawned"] is False
    assert payload["registered"] is False
    assert port.created == [] and port.resumes == []
    database = Database.open(state_dir / "state.db")
    try:
        row = database.execute(
            "SELECT state, workspace_uuid, surface_uuid, generation "
            "FROM cmux_surface_bindings WHERE binding_id = 'sb-reviewer-3'"
        ).fetchone()
        assert tuple(row) == ("active", NEW.workspace_uuid, NEW.surface_uuid, 3)
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                (RELINKED_EVENT,),
            )
            == 1
        )
    finally:
        database.close()


def test_e_restore_channel_fallback_names_the_reviewer_lane_not_the_builder(
    configured_repo: tuple[Path, Path],
) -> None:
    """M5: with nothing to relink, the no_active_lead clear is scoped to the
    session's own lane -- never the project's active Builder session."""

    repo_root, state_dir = configured_repo
    cli_tests._write_cmux_config(repo_root)
    cli_tests._write_profiles_config(repo_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        _seed_reviewer_rows(database, state="closed", bound_session=REVIEWER_SESSION)
        _insert_lead(
            database,
            "sb-builder",
            session_id=OTHER_SESSION,
            state="active",
            cell_id="cell-demo",
            lane_role="development",
            profile_alias="max-a",
            ref=surfaces_tests.LEAD,
        )
    finally:
        database.close()

    result = cli_tests.invoke(
        [
            *cli_tests.base_arguments(configured_repo),
            "restore-channel",
            "--project",
            "demo",
            "--session",
            REVIEWER_SESSION,
            "--json",
        ]
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["error"] == "no_active_lead"
    assert OTHER_SESSION not in payload["clear"]
    assert payload["clear"] == (
        f"if session {REVIEWER_SESSION} still runs, quit it first "
        f"(`pgrep -fl -- {REVIEWER_SESSION}`, then `kill <pid>`); then "
        "hermes-orchestrator start-lane --project demo --lane review"
    )


def test_restore_channel_reviewer_seat_relinks(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-579 S13: a fresh reviewer session -- one restore-channel has
    never seen and that names none of the seat's recorded bindings --
    still relinks the project's reviewer seat, because ``--lane review``
    widens the stale/lost lookup to ``reviewer_seat_cell_id`` instead of
    the passed --session. The relink itself still proves and re-activates
    the seat's OWN recorded session (M10), never the fresh one."""

    import time
    from datetime import UTC, datetime

    repo_root, state_dir = configured_repo
    cli_tests._write_cmux_config(repo_root)
    cli_tests._write_profiles_config(repo_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    seat_pid = 999_997
    try:
        _seed_reviewer_rows(database, state="stale", bound_session=REVIEWER_SESSION)
        CmuxSurfaceBindings(
            database=database, events=EventStore(database)
        ).record_classic("sb-reviewer-3", REVIEWER_SESSION)
        _register(
            database,
            "reg-reviewer-prior",
            cell_id="reviewer-seat:demo",
            session_id=REVIEWER_SESSION,
            profile_alias="max-d",
            generation=3,
            seat_pid=seat_pid,
            project_key="demo",
            connected_at=(datetime.now(UTC) - timedelta(minutes=30)).isoformat(),
        )
    finally:
        database.close()
    root = ProcessCandidate(
        pid=seat_pid,
        ppid=1,
        argv=("claude", "--resume", REVIEWER_SESSION),
        create_time=time.time() - 3600,
        cwd=str(repo_root),
    )
    port = ProcessPort()
    port.workspaces = {NEW.workspace_uuid: {NEW.surface_uuid: [seat_pid]}}
    monkeypatch.setattr(
        "hermes_orchestrator.cli.CmuxCliAdapter", lambda *a, **k: port
    )
    monkeypatch.setattr(
        "hermes_orchestrator.lead_restart.default_root_probe",
        lambda session_id: root if session_id == REVIEWER_SESSION else None,
    )
    monkeypatch.setattr(cli, "Keychain", lambda *a, **k: object())
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(
        "hermes_orchestrator.channel_restore.RELINK_POLL_SECONDS", 0.01
    )

    fresh_session = "9c1d2e3f-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
    result = cli_tests.invoke(
        [
            *cli_tests.base_arguments(configured_repo),
            "restore-channel",
            "--project",
            "demo",
            "--session",
            fresh_session,
            "--lane",
            "review",
            "--wait-seconds",
            "0",
            "--json",
        ]
    )

    # 3: relinked (the seat's own session, proven live), but its sidecar
    # has not re-registered yet.
    assert result.exit_code == 3, result.output
    payload = json.loads(result.stdout)
    assert payload["relinked"] is True and payload["respawned"] is False
    assert payload["registered"] is False
    assert payload["session_id"] == REVIEWER_SESSION
    assert port.created == [] and port.resumes == []
    database = Database.open(state_dir / "state.db")
    try:
        row = database.execute(
            "SELECT state, workspace_uuid, surface_uuid, generation "
            "FROM cmux_surface_bindings WHERE binding_id = 'sb-reviewer-3'"
        ).fetchone()
        assert tuple(row) == ("active", NEW.workspace_uuid, NEW.surface_uuid, 3)
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                (RELINKED_EVENT,),
            )
            == 1
        )
    finally:
        database.close()


def test_restore_channel_reviewer_hint_does_not_touch_a_builders_cell(
    configured_repo: tuple[Path, Path],
) -> None:
    """Correction e677d58a packet 5, case A: before this correction, the
    reviewer-hint lookup matched ANY active binding by ``session_id = ?
    OR cell_id = ?`` and took the highest generation across BOTH -- so a
    Builder's own session, with its own active binding at a higher
    generation on its OWN cell, won the reviewer cell outright and would
    have been operated on as if it were the reviewer. The lookup must be
    scoped to the reviewer cell only: the Builder's session is never even
    a candidate, and the reviewer cell -- bound to someone else -- is
    refused, not silently restored under the Builder's identity."""

    repo_root, state_dir = configured_repo
    cli_tests._write_cmux_config(repo_root)
    cli_tests._write_profiles_config(repo_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    builder_session = "1a2b3c4d-1111-4a1a-8a1a-1a2b3c4d5e6f"
    database = Database.open(state_dir / "state.db")
    try:
        _insert_lead(
            database,
            "sb-builder-1",
            session_id=builder_session,
            state="active",
            generation=9,
            project_key="demo",
            cell_id="cell-demo",
            lane_role="development",
        )
        _insert_lead(
            database,
            "sb-reviewer-1",
            session_id=REVIEWER_SESSION,
            state="active",
            generation=3,
        )
        before = _snapshot(database)
    finally:
        database.close()

    result = cli_tests.invoke(
        [
            *cli_tests.base_arguments(configured_repo),
            "restore-channel",
            "--project",
            "demo",
            "--session",
            builder_session,
            "--lane",
            "review",
            "--json",
        ]
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["error"] == "session_mismatch"
    assert "reviewer-seat:demo" in payload["detail"]
    assert "cell-demo" not in payload["detail"]

    database = Database.open(state_dir / "state.db")
    try:
        after = _snapshot(database)
    finally:
        database.close()
    assert after == before


def test_restore_channel_reviewer_hint_refuses_a_session_it_never_held(
    configured_repo: tuple[Path, Path],
) -> None:
    """Correction e677d58a packet 5, case B: before this correction, the
    reviewer-hint lookup matched the reviewer cell by ``cell_id`` alone
    and ignored ``session_id`` entirely, so a fresh ``--session`` that
    never held the reviewer cell's active binding restored it anyway --
    silently substituting one session's identity for another's. Neither
    a direct session match nor a recorded predecessor (an earlier
    generation of this cell this session actually held) exists here, so
    this refuses typed and zero-write instead."""

    repo_root, state_dir = configured_repo
    cli_tests._write_cmux_config(repo_root)
    cli_tests._write_profiles_config(repo_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    fresh_session = "2b3c4d5e-2222-4b2b-8b2b-2b3c4d5e6f70"
    database = Database.open(state_dir / "state.db")
    try:
        _insert_lead(
            database,
            "sb-reviewer-1",
            session_id=REVIEWER_SESSION,
            state="active",
            generation=3,
        )
        before = _snapshot(database)
    finally:
        database.close()

    result = cli_tests.invoke(
        [
            *cli_tests.base_arguments(configured_repo),
            "restore-channel",
            "--project",
            "demo",
            "--session",
            fresh_session,
            "--lane",
            "review",
            "--json",
        ]
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["error"] == "session_mismatch"
    assert REVIEWER_SESSION in payload["detail"]
    assert fresh_session in payload["detail"]

    database = Database.open(state_dir / "state.db")
    try:
        after = _snapshot(database)
    finally:
        database.close()
    assert after == before


def test_restore_channel_reviewer_hint_allows_a_recorded_predecessor(
    configured_repo: tuple[Path, Path],
) -> None:
    """Correction e677d58a packet 5: a session that is NOT the reviewer
    cell's current active binding but DID hold this exact cell at an
    earlier generation (a recorded predecessor) is still accepted --
    the fix compares against the active binding or its predecessor,
    never the active binding alone."""

    repo_root, state_dir = configured_repo
    cli_tests._write_cmux_config(repo_root)
    cli_tests._write_profiles_config(repo_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        _insert_lead(
            database,
            "sb-reviewer-old",
            session_id=REVIEWER_SESSION,
            state="closed",
            generation=2,
        )
        _insert_lead(
            database,
            "sb-reviewer-new",
            session_id=OTHER_SESSION,
            state="active",
            generation=3,
        )
    finally:
        database.close()

    result = cli_tests.invoke(
        [
            *cli_tests.base_arguments(configured_repo),
            "restore-channel",
            "--project",
            "demo",
            "--session",
            REVIEWER_SESSION,
            "--lane",
            "review",
            "--json",
        ]
    )

    # The predecessor check lets the lookup resolve the reviewer cell
    # (never refused as session_mismatch); whatever happens past that
    # point (no live process to relink here) is a different refusal.
    payload = json.loads(result.stdout)
    assert payload.get("error") != "session_mismatch"


def test_restore_channel_reviewer_seat_with_no_binding_refuses(
    configured_repo: tuple[Path, Path],
) -> None:
    """INFRA-579 S13: a reviewer seat's fresh session -- registered in
    ``worker_bindings`` (auto-detected via reviewer_seat_cell_id, no
    ``--lane`` needed) but with no ``cmux_surface_bindings`` row and no
    live process to relink -- refuses no_active_lead naming the
    Reviewer's own takeover, never the Builder's --issue text, and
    writes nothing but the refusal's own journal event."""

    repo_root, state_dir = configured_repo
    cli_tests._write_cmux_config(repo_root)
    cli_tests._write_profiles_config(repo_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    fresh_session = "5f6a7b8c-9d0e-4f1a-8b2c-3d4e5f6a7b8c"
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) VALUES "
                "('worker-reviewer', 'reviewer-seat:demo', 1, ?, 'max-d', "
                "'active', ?)",
                (fresh_session, NOW.isoformat()),
            )
        before = _snapshot(database)
        before_worker_rows = [
            dict(row)
            for row in database.execute(
                "SELECT * FROM worker_bindings ORDER BY binding_id"
            ).fetchall()
        ]
        before_events = database.scalar("SELECT COUNT(*) FROM events")
    finally:
        database.close()

    result = cli_tests.invoke(
        [
            *cli_tests.base_arguments(configured_repo),
            "restore-channel",
            "--project",
            "demo",
            "--session",
            fresh_session,
            "--json",
        ]
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["error"] == "no_active_lead"
    release_cmd = (
        "hermes-orchestrator start-lane --lane review --release --project demo"
    )
    recover_cmd = "hermes-orchestrator start-lane --lane review --project demo"
    assert "--issue" not in payload["clear"]
    assert payload["clear"] == (
        f"`{release_cmd}` takes over a hand-launched seat (clears any "
        f"lease it left behind), then `{recover_cmd}` adopts or launches "
        "the managed Reviewer"
    )

    database = Database.open(state_dir / "state.db")
    try:
        after = _snapshot(database)
        after_worker_rows = [
            dict(row)
            for row in database.execute(
                "SELECT * FROM worker_bindings ORDER BY binding_id"
            ).fetchall()
        ]
        after_events = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type != 'channel_restore.refused'"
        )
        refusal_events = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'channel_restore.refused'"
        )
    finally:
        database.close()
    assert after == before
    assert after_worker_rows == before_worker_rows
    assert after_events == before_events
    assert refusal_events == 1


# -- INFRA-583: a seat with a pending channel wake and no live channel ---------

PENDING_PACKET = "2d6d0b52bc333cabd803ce54b4c3a2b3"
PENDING_EVENT = "051e497eb7a04f0384b2e62e23ed6a77"


def _seed_unregistered_reviewer(state_dir: Path, *, registration: str | None) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        _insert_lead(
            database, "sb-reviewer-6", session_id=REVIEWER_SESSION, state="active",
            generation=6,
        )
        # A registered Builder cell's session with its own pending event
        # must not be attributed to the reviewer seat.
        _insert_lead(
            database, "sb-builder-2", session_id=OTHER_SESSION, state="active",
            generation=2, cell_id="cell-demo", lane_role="development",
            profile_alias="max-b",
            ref=CmuxSurfaceRef(workspace_uuid="w" * 8, surface_uuid="s" * 8),
        )
        with database.transaction() as connection:
            for event_id, packet_id, cell_id, session_id in (
                (PENDING_EVENT, PENDING_PACKET, "reviewer-seat:demo", REVIEWER_SESSION),
                ("e" * 32, "f" * 32, "cell-demo", OTHER_SESSION),
            ):
                connection.execute(
                    "INSERT INTO channel_events(event_id, kind, packet_id, "
                    "cell_id, session_id, state, attempts, created_at, "
                    "updated_at) VALUES (?, 'HARNESS_PACKET_READY', ?, ?, ?, "
                    "'pending', 0, ?, ?)",
                    (
                        event_id, packet_id, cell_id, session_id,
                        NOW.isoformat(), NOW.isoformat(),
                    ),
                )
            connection.execute(
                "INSERT INTO channel_registrations(registration_id, "
                "project_key, cell_id, session_id, profile_alias, generation, "
                "state, connected_at) VALUES ('reg-builder', 'demo', "
                "'cell-demo', ?, 'max-b', 2, 'active', ?)",
                (OTHER_SESSION, NOW.isoformat()),
            )
            if registration is not None:
                connection.execute(
                    "INSERT INTO channel_registrations(registration_id, "
                    "project_key, cell_id, session_id, profile_alias, "
                    "generation, state, connected_at, closed_at, close_reason) "
                    "VALUES ('reg-reviewer', 'demo', 'reviewer-seat:demo', ?, "
                    "'max-d', 6, ?, ?, ?, ?)",
                    (
                        REVIEWER_SESSION,
                        registration,
                        NOW.isoformat(),
                        None if registration == "active" else NOW.isoformat(),
                        None if registration == "active" else "disconnected",
                    ),
                )
    finally:
        database.close()


@pytest.mark.parametrize(
    ("registration", "reason"),
    [
        (None, "CHANNEL_NEVER_REGISTERED"),
        ("closed", "CHANNEL_CLOSED: disconnected"),
    ],
)
def test_infra583_board_and_stuck_name_an_unregistered_seat_with_a_pending_wake(
    configured_repo: tuple[Path, Path], registration: str | None, reason: str
) -> None:
    _repo, state_dir = configured_repo
    state_dir.mkdir(parents=True, exist_ok=True)
    Database.open(state_dir / "state.db").close()
    _seed_unregistered_reviewer(state_dir, registration=registration)
    arguments = cli_tests.base_arguments(configured_repo)
    clear = (
        f"hermes-orchestrator restore-channel --project demo "
        f"--session {REVIEWER_SESSION}"
    )

    result = cli_tests.invoke([*arguments, "board", "--project", "demo", "--json"])
    assert result.exit_code == 0, result.output
    [board] = json.loads(result.stdout)
    [fence] = [
        f for f in board["fences"] if f["kind"] == "seat_channel_unregistered"
    ]
    assert fence["identity"] == "sb-reviewer-6"
    assert fence["clear"] == clear
    assert f"reviewer seat reviewer-seat:demo session {REVIEWER_SESSION}" in (
        fence["detail"]
    )
    assert "binding generation 6 has 1 undelivered channel event(s)" in (
        fence["detail"]
    )
    assert f"oldest packet {PENDING_PACKET}" in fence["detail"]
    assert f"no live channel registration ({reason})" in fence["detail"]

    stuck = cli_tests.invoke([*arguments, "stuck", "--project", "demo", "--json"])
    assert stuck.exit_code == 0, stuck.output
    [item] = [
        i for i in json.loads(stuck.stdout)
        if i["code"] == "seat_channel_unregistered"
    ]
    assert item["subject"] == "fence"
    assert item["identity"] == "sb-reviewer-6"
    assert item["clear"] == clear
    assert item["operator_only"] is False

    text = cli_tests.invoke([*arguments, "stuck", "--project", "demo"])
    assert text.exit_code == 0, text.output
    assert "seat_channel_unregistered" in text.stdout
    assert clear in text.stdout


def test_infra583_a_live_registration_or_an_acked_wake_clears_the_fence(
    configured_repo: tuple[Path, Path],
) -> None:
    _repo, state_dir = configured_repo
    state_dir.mkdir(parents=True, exist_ok=True)
    Database.open(state_dir / "state.db").close()
    _seed_unregistered_reviewer(state_dir, registration="active")
    arguments = cli_tests.base_arguments(configured_repo)

    def fences() -> list[dict[str, Any]]:
        result = cli_tests.invoke(
            [*arguments, "board", "--project", "demo", "--json"]
        )
        assert result.exit_code == 0, result.output
        [board] = json.loads(result.stdout)
        return [
            f for f in board["fences"] if f["kind"] == "seat_channel_unregistered"
        ]

    assert fences() == []

    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE channel_registrations SET state = 'closed', "
                "closed_at = ?, close_reason = 'disconnected' "
                "WHERE registration_id = 'reg-reviewer'",
                (NOW.isoformat(),),
            )
    finally:
        database.close()
    assert [f["identity"] for f in fences()] == ["sb-reviewer-6"]

    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE channel_events SET state = 'acked', acked_at = ? "
                "WHERE event_id = ?",
                (NOW.isoformat(), PENDING_EVENT),
            )
    finally:
        database.close()
    assert fences() == []
