"""INFRA-491: a clean fleet restart re-adopts each rotated Builder cell.

Every Claude seat exited, the dead-worker sweep retired both Builder
cells to ``failed``, and the operator resumed the SAME sessions in the
SAME cmux surfaces. ``start-lane --lane development`` must re-adopt each
cell with no hand repair -- including the agent-orchestration shape,
whose surface binding generation (bumped by lead rotations and a lost
seat) differs from its worker binding generation. The pr2 shape has the
two counters equal by coincidence and was already adoptable.

These drive the real ``start-lane`` entry point on a migrated state
database: the retirement is the real :class:`CmuxDeadLeadSweep`, the
adoption the real ``CmuxSurfaceBindings``; only cmux, the ``ps`` worker
probe, and the (unreached) launch composition are fakes.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxDeadLeadSweep, CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from tests.test_cli import base_arguments, invoke

NOW = "2026-09-22T21:00:00+00:00"
REBUILT_WORKSPACE = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"


@dataclass(frozen=True)
class Shape:
    """One project's Builder cell as the live restart found it."""

    project: str
    cell_id: str
    session_id: str
    profile_alias: str
    workspace_uuid: str
    surface_uuid: str
    worker_generation: int
    surface_generation: int
    active_claims: int


# agent-orchestration: worker gen 3, surface gen 7 after lead rotations.
AO = Shape(
    project="ao",
    cell_id="fcf9f909-b508-4203-93a6-270280e02b6c",
    session_id="ac4a55a8-d9ad-4838-a5fb-924d55905b64",
    profile_alias="max-a",
    workspace_uuid="11111111-1111-4111-8111-111111111111",
    surface_uuid="11111111-1111-4111-8111-222222222222",
    worker_generation=3,
    surface_generation=7,
    active_claims=15,
)
# pr2-reboot: both counters 3 by coincidence.
PR2 = Shape(
    project="pr2",
    cell_id="7b7e97d4-2859-40f1-a308-6ae53fd43519",
    session_id="0c257ebc-aeef-4baf-a945-682a5d7215dc",
    profile_alias="max-b",
    workspace_uuid="33333333-3333-4333-8333-333333333333",
    surface_uuid="33333333-3333-4333-8333-444444444444",
    worker_generation=3,
    surface_generation=3,
    active_claims=21,
)


class FakeCmux:
    """The cmux control port: after the restart every surface survives in
    one rebuilt workspace."""

    def __init__(self, live_surfaces: set[str]) -> None:
        self.live_surfaces = live_surfaces
        self.workspaces = {REBUILT_WORKSPACE}

    async def ping(self) -> None:
        return None

    async def live_workspace_uuids(self) -> frozenset[str]:
        return frozenset(self.workspaces)

    async def surface_alive(self, ref: CmuxSurfaceRef) -> bool:
        return (
            ref.workspace_uuid in self.workspaces
            and ref.surface_uuid in self.live_surfaces
        )


@pytest.fixture
def fleet_repo(configured_repo: tuple[Path, Path]) -> tuple[Path, Path]:
    repo_root, _state_dir = configured_repo
    (repo_root / "config" / "projects.yaml").write_text(
        "projects:\n"
        + "".join(
            f"  {name}:\n"
            "    linear_team: ENG\n"
            f"    repo_path: {repo_root}\n"
            "    integration_branch: main\n"
            f"    github_repo: owner/{name}\n"
            for name in ("demo", AO.project, PR2.project)
        ),
        encoding="utf-8",
    )
    (repo_root / "config" / "cmux.yaml").write_text(
        "cli:\n  - /usr/bin/false\n", encoding="utf-8"
    )
    assert invoke([*base_arguments(configured_repo), "init"]).exit_code == 0
    return configured_repo


@contextmanager
def _open(state_dir: Path) -> Iterator[Database]:
    database = Database.open(state_dir / "state.db")
    try:
        yield database
    finally:
        database.close()


def _bindings(database: Database) -> CmuxSurfaceBindings:
    return CmuxSurfaceBindings(database=database, events=EventStore(database))


def _seed_live_cell(database: Database, shape: Shape) -> None:
    """A healthy, rotated Builder cell before the restart: retired older
    worker and surface generations, the active pair, its classic-seat
    evidence, profile lease, and the open work claims naming the cell."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?, 'development')",
            (
                shape.cell_id,
                shape.project,
                shape.profile_alias,
                shape.session_id,
                NOW,
                NOW,
            ),
        )
        for generation in range(1, shape.worker_generation + 1):
            current = generation == shape.worker_generation
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, cmux_surface_uuid, state, bound_at, "
                "retired_at, retired_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"wb-{shape.project}-{generation}",
                    shape.cell_id,
                    generation,
                    shape.session_id if current else f"old-{generation}",
                    shape.profile_alias,
                    shape.surface_uuid if current else None,
                    "active" if current else "retired",
                    NOW,
                    None if current else NOW,
                    None if current else "rotated",
                ),
            )
        for generation in range(1, shape.surface_generation + 1):
            current = generation == shape.surface_generation
            connection.execute(
                "INSERT INTO cmux_surface_bindings(binding_id, role, "
                "project_key, cell_id, session_id, profile_alias, "
                "workspace_uuid, surface_uuid, generation, state, created_at, "
                "updated_at, lane_role) VALUES "
                "(?, 'lead', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'development')",
                (
                    f"sb-{shape.project}-{generation}",
                    shape.project,
                    shape.cell_id,
                    shape.session_id if current else f"old-surface-{generation}",
                    shape.profile_alias,
                    shape.workspace_uuid,
                    shape.surface_uuid,
                    generation,
                    "active" if current else "closed",
                    NOW,
                    NOW,
                ),
            )
        connection.execute(
            "INSERT INTO profile_leases(profile_alias, project_key, state, "
            "acquired_at, lane_role) VALUES (?, ?, 'active', ?, 'development')",
            (shape.profile_alias, shape.project, NOW),
        )
        for index in range(shape.active_claims):
            connection.execute(
                "INSERT INTO work_claims(claim_id, project_key, issue_id, "
                "cell_id, role, state, opened_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'development', 'active', ?, ?)",
                (
                    f"claim-{shape.project}-{index}",
                    shape.project,
                    f"ENG-{index}",
                    shape.cell_id,
                    NOW,
                    NOW,
                ),
            )
    _bindings(database).record_classic(
        f"sb-{shape.project}-{shape.surface_generation}", shape.session_id
    )


def _clean_fleet_restart(state_dir: Path, *shapes: Shape) -> None:
    """Seed the live fleet, then let the real dead-worker sweep observe
    every seat exited -- the state the 2026-09-22 restart left behind."""

    with _open(state_dir) as database:
        for shape in shapes:
            _seed_live_cell(database, shape)
        sweep = CmuxDeadLeadSweep(
            bindings=_bindings(database),
            port=FakeCmux(set()),  # type: ignore[arg-type]
            database=database,
            events=EventStore(database),
            worker_alive=lambda _session: False,
        )
        retired = asyncio.run(sweep.tick())
        assert sorted(retired) == sorted(
            f"sb-{s.project}-{s.surface_generation}" for s in shapes
        )
        for shape in shapes:
            assert _cell_state(database, shape) == "failed"


def _cell_state(database: Database, shape: Shape) -> str:
    row = database.execute(
        "SELECT state FROM project_cells WHERE cell_id = ?", (shape.cell_id,)
    ).fetchone()
    return str(row["state"])


def _snapshot(state_dir: Path) -> tuple[object, ...]:
    """Every row the adoption could touch, for zero-write assertions."""

    with _open(state_dir) as database:
        return tuple(
            tuple(tuple(row) for row in database.execute(query).fetchall())
            for query in (
                "SELECT * FROM project_cells ORDER BY cell_id",
                "SELECT * FROM cmux_surface_bindings ORDER BY binding_id",
                "SELECT * FROM worker_bindings ORDER BY binding_id",
                "SELECT * FROM profile_leases ORDER BY profile_alias",
                "SELECT * FROM work_claims ORDER BY claim_id",
                "SELECT COUNT(*) FROM events",
            )
        )


def _install_ports(
    monkeypatch: pytest.MonkeyPatch,
    *,
    live_surfaces: set[str],
    live_sessions: set[str],
) -> list[str]:
    """Fake cmux and the ``ps`` worker probe; stub the launch composition
    so a start-lane that fails to adopt is visible as a dispatch."""

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.cells import ProjectCell

    port = FakeCmux(live_surfaces)
    monkeypatch.setattr(cli_module, "CmuxCliAdapter", lambda *a, **k: port)
    monkeypatch.setattr(
        cli_module,
        "managed_claude_worker_alive",
        lambda session: session in live_sessions,
    )
    dispatched: list[str] = []

    class _Cells:
        def __init__(self, database: Database) -> None:
            self._database = database

        def active_cell(self, project_key: str, lane_role: str) -> object | None:
            import uuid

            row = self._database.execute(
                "SELECT * FROM project_cells WHERE project_key = ? "
                "AND lane_role = ? AND state = 'active'",
                (project_key, lane_role),
            ).fetchone()
            if row is None:
                return None
            return ProjectCell(
                cell_id=str(row["cell_id"]),
                project_key=project_key,
                state="active",
                profile_alias=str(row["profile_alias"]),
                session_id=uuid.UUID(str(row["session_id"])),
                lane_role=lane_role,
            )

        async def dispatch(self, issue_id: str, **_kwargs: object) -> object:
            dispatched.append(issue_id)
            raise AssertionError("a re-adoptable lane must never dispatch")

    monkeypatch.setattr(
        cli_module,
        "_open_rotation_collaborators",
        lambda settings, runtime, **_kwargs: (_Cells(runtime.database), None),
    )
    return dispatched


def _start_lane(repo: tuple[Path, Path], project: str, *extra: str) -> object:
    return invoke(
        [
            *base_arguments(repo),
            "start-lane",
            "--project",
            project,
            "--lane",
            "development",
            *extra,
            "--json",
        ]
    )


def _readopted_events(state_dir: Path, shape: Shape) -> list[dict[str, object]]:
    with _open(state_dir) as database:
        rows = database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'cmux_binding.readopted' AND aggregate_id = ?",
            (f"sb-{shape.project}-{shape.surface_generation}",),
        ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


@pytest.mark.parametrize("extra", [(), ("--issue", "ENG-1")])
def test_start_lane_readopts_both_builder_cells_after_clean_fleet_restart(
    fleet_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    extra: tuple[str, ...],
) -> None:
    """Normal success, for the AO shape (worker gen != surface gen) and
    the pr2 shape, both with and without ``--issue`` -- the two forms
    that refused live. Then replay: a second start-lane writes nothing."""

    _repo_root, state_dir = fleet_repo
    _clean_fleet_restart(state_dir, AO, PR2)
    dispatched = _install_ports(
        monkeypatch,
        live_surfaces={AO.surface_uuid, PR2.surface_uuid},
        live_sessions={AO.session_id, PR2.session_id},
    )

    for shape in (AO, PR2):
        result = _start_lane(fleet_repo, shape.project, *extra)
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["status"] == "already_running"
        assert payload["cell_id"] == shape.cell_id
        assert payload["session_id"] == shape.session_id

        with _open(state_dir) as database:
            assert _cell_state(database, shape) == "active"
            binding = _bindings(database).active_lead(shape.cell_id)
            assert binding is not None
            # Same seat: same binding, session, surface and generation
            # (the one the channel registers at); new workspace only.
            assert binding.binding_id == (
                f"sb-{shape.project}-{shape.surface_generation}"
            )
            assert binding.generation == shape.surface_generation
            assert binding.session_id == shape.session_id
            assert binding.surface_uuid == shape.surface_uuid
            assert binding.workspace_uuid == REBUILT_WORKSPACE
            lease = database.execute(
                "SELECT project_key, lane_role FROM profile_leases "
                "WHERE profile_alias = ?",
                (shape.profile_alias,),
            ).fetchone()
            assert tuple(lease) == (shape.project, "development")
            worker = database.execute(
                "SELECT generation, session_id FROM worker_bindings "
                "WHERE cell_id = ? AND state = 'active'",
                (shape.cell_id,),
            ).fetchone()
            # The worker counter is untouched: adoption never rotates.
            assert tuple(worker) == (shape.worker_generation, shape.session_id)
            claims = database.execute(
                "SELECT COUNT(*) FROM work_claims WHERE cell_id = ? "
                "AND state = 'active'",
                (shape.cell_id,),
            ).fetchone()[0]
            assert claims == shape.active_claims
        events = _readopted_events(state_dir, shape)
        assert len(events) == 1
        assert events[0]["reason"] == "surviving_worker_readopted"
        assert events[0]["generation"] == shape.surface_generation

    assert dispatched == []

    before = _snapshot(state_dir)
    for shape in (AO, PR2):
        replay = _start_lane(fleet_repo, shape.project, *extra)
        assert replay.exit_code == 0, replay.output
        assert json.loads(replay.stdout)["status"] == "already_running"
    assert _snapshot(state_dir) == before


def test_start_lane_refuses_readoption_with_zero_writes_when_worker_is_gone(
    fleet_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refusal: the surface survived but the session was never resumed.
    Nothing is adopted, nothing written, and start-lane reports the lane
    empty exactly as before."""

    _repo_root, state_dir = fleet_repo
    _clean_fleet_restart(state_dir, AO)
    _install_ports(
        monkeypatch, live_surfaces={AO.surface_uuid}, live_sessions=set()
    )
    before = _snapshot(state_dir)

    result = _start_lane(fleet_repo, AO.project)

    assert result.exit_code == 1
    assert "no live cell" in json.loads(result.stdout)["error"]
    assert _snapshot(state_dir) == before


def test_start_lane_refuses_readoption_of_a_superseded_surface_generation(
    fleet_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Identity: only the cell's NEWEST lead surface generation is the
    seat. A dead-swept binding that a newer generation superseded names
    a seat the channel no longer registers at, and is refused with zero
    writes even though its session and surface are live."""

    _repo_root, state_dir = fleet_repo
    _clean_fleet_restart(state_dir, AO)
    with _open(state_dir) as database, database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, project_key, "
            "cell_id, session_id, profile_alias, workspace_uuid, "
            "surface_uuid, generation, state, created_at, updated_at, "
            "lane_role) VALUES ('sb-ao-newer', 'lead', ?, ?, ?, ?, ?, ?, ?, "
            "'lost', ?, ?, 'development')",
            (
                AO.project,
                AO.cell_id,
                AO.session_id,
                AO.profile_alias,
                AO.workspace_uuid,
                AO.surface_uuid,
                AO.surface_generation + 1,
                NOW,
                NOW,
            ),
        )
    _install_ports(
        monkeypatch,
        live_surfaces={AO.surface_uuid},
        live_sessions={AO.session_id},
    )
    before = _snapshot(state_dir)

    result = _start_lane(fleet_repo, AO.project)

    assert result.exit_code == 1
    assert _snapshot(state_dir) == before


def test_crash_mid_adopt_leaves_the_failed_cell_unchanged_and_replay_adopts(
    fleet_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupted action: a crash inside the adoption transaction (here,
    at the readopted event append) rolls back every write; the next
    start-lane re-derives everything and adopts exactly once."""

    _repo_root, state_dir = fleet_repo
    _clean_fleet_restart(state_dir, AO)
    _install_ports(
        monkeypatch,
        live_surfaces={AO.surface_uuid},
        live_sessions={AO.session_id},
    )
    before = _snapshot(state_dir)
    original = EventStore.append

    def crash(self: EventStore, connection: object, event: object) -> object:
        if getattr(event, "event_type", None) == "cmux_binding.readopted":
            raise ValueError("crash mid-adopt")
        return original(self, connection, event)  # type: ignore[arg-type]

    monkeypatch.setattr(EventStore, "append", crash)
    crashed = _start_lane(fleet_repo, AO.project)
    assert crashed.exit_code == 1
    assert _snapshot(state_dir) == before

    monkeypatch.setattr(EventStore, "append", original)
    result = _start_lane(fleet_repo, AO.project)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "already_running"
    assert len(_readopted_events(state_dir, AO)) == 1
