"""INFRA-341 Slice A: the console browser surface, end to end.

Covers the concrete acceptance items for this slice against the fake
port shared with ``tests/test_orchestrator_workspace.py``: fresh
create, idempotent adopt, an operator-closed console surface restored
in place, a legacy two-terminal layout migrated to the browser console
(an unrelated pane tolerated, the coordinator untouched), a crash
between pane creation and the durable bind recovered without
duplication, an owner restart adopting exactly once, and the durable-
intent guarantee that ``ensure()`` never writes to
``system_operating_state`` or ``project_pauses``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.orchestrator_workspace import (
    CONSOLE_ROLE,
    LOWER_ROLE,
    OrchestratorWorkspaceLifecycle,
    OrchestratorWorkspaceOwner,
    WorkspaceRefused,
)
from tests.test_orchestrator_workspace import (
    CONSOLE_URL,
    HERMES_COMMAND,
    MARKER,
    REPO_ROOT,
    STATE_DIR,
    FakePane,
    FakeWorkspacePort,
)


@pytest.fixture
def database(tmp_path: Path) -> Database:
    opened = Database.open(tmp_path / "state.db")
    yield opened
    opened.close()


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    return CmuxSurfaceBindings(database=database, events=EventStore(database))


def _lifecycle(
    port: FakeWorkspacePort, bindings: CmuxSurfaceBindings
) -> OrchestratorWorkspaceLifecycle:
    return OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        console_url=CONSOLE_URL,
        lineage=port,
    )


# ---------------------------------------------------------------------------
# Item 1: fresh create yields coordinator + console browser surface at
# the origin, and exactly one binding.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fresh_create_yields_coordinator_and_console_with_one_binding(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = _lifecycle(port, bindings)

    state = await owner.ensure()

    assert state.outcome == "created"
    assert len(port.created) == 1
    workspace = port.workspaces[state.workspace_uuid]
    assert len(workspace.panes) == 2

    binding = bindings.active_orchestrator()
    assert binding is not None
    assert binding.surface_uuid == state.upper.surface_uuid
    assert binding.workspace_uuid == state.workspace_uuid

    kinds = await port.workspace_surfaces(state.workspace_uuid)
    console_kind = next(
        row for row in kinds if row.surface_uuid == state.upper.surface_uuid
    )
    assert console_kind.kind == "browser"
    assert console_kind.url == CONSOLE_URL
    lower_kind = next(
        row for row in kinds if row.surface_uuid == state.lower.surface_uuid
    )
    assert lower_kind.kind == "terminal"


# ---------------------------------------------------------------------------
# Item 2: second ensure adopts, no new workspace/surface/binding.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_second_ensure_adopts_with_zero_new_resources(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = _lifecycle(port, bindings)
    first = await owner.ensure()

    second = await owner.ensure()

    assert second.outcome == "adopted"
    assert second.workspace_uuid == first.workspace_uuid
    assert second.upper == first.upper
    assert second.lower == first.lower
    assert second.binding_id == first.binding_id
    assert second.generation == first.generation
    assert len(port.created) == 1
    assert len(port.workspaces) == 1
    assert port.respawns == []
    assert port.closed == []


# ---------------------------------------------------------------------------
# Item 3: console surface closed -> ensure restores it, same workspace,
# coordinator surface and session untouched, binding surface updated in
# one transaction (same generation -- no successor row).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_closed_console_surface_is_restored_in_place(
    bindings: CmuxSurfaceBindings, database: Database
) -> None:
    port = FakeWorkspacePort()
    owner = _lifecycle(port, bindings)
    first = await owner.ensure()
    binding_before = bindings.active_orchestrator()
    assert binding_before is not None
    await port.close_surface(first.upper)

    recovered = await owner.ensure()

    assert recovered.outcome == "console_restored"
    assert recovered.workspace_uuid == first.workspace_uuid
    # The coordinator pane and its durable session are untouched: same
    # surface, no respawn, nothing closed.
    assert recovered.lower == first.lower
    assert port.respawns == []
    assert port.closed == []
    # A NEW console surface took over the SAME binding row -- no
    # successor generation, no second workspace.
    assert recovered.upper != first.upper
    assert len(port.workspaces) == 1
    assert len(port.created) == 1

    binding_after = bindings.active_orchestrator()
    assert binding_after is not None
    assert binding_after.binding_id == binding_before.binding_id
    assert binding_after.generation == binding_before.generation
    assert binding_after.surface_uuid == recovered.upper.surface_uuid

    # Exactly one row for this binding_id -- the surface moved via
    # UPDATE, never a second INSERT.
    count = database.scalar(
        "SELECT count(*) FROM cmux_surface_bindings WHERE binding_id = ?",
        (binding_after.binding_id,),
    )
    assert count == 1

    kinds = await port.workspace_surfaces(recovered.workspace_uuid)
    console_kind = next(
        row
        for row in kinds
        if row.surface_uuid == recovered.upper.surface_uuid
    )
    assert console_kind.kind == "browser"
    assert console_kind.url == CONSOLE_URL

    # Idempotent: a third ensure is a pure adoption.
    settled = await owner.ensure()
    assert settled.outcome == "adopted"
    assert settled.upper == recovered.upper


@pytest.mark.asyncio
async def test_console_navigated_to_another_origin_is_restored_not_rebuilt(
    bindings: CmuxSurfaceBindings,
) -> None:
    """Coordinator correction: a bound browser surface at the WRONG
    origin (an operator navigated it elsewhere, or the console moved)
    is OURS -- it must be closed and reopened in place exactly like a
    missing console, never left to fall through to a full workspace
    rebuild (which would kill the coordinator session)."""

    port = FakeWorkspacePort()
    owner = _lifecycle(port, bindings)
    first = await owner.ensure()
    binding_before = bindings.active_orchestrator()
    assert binding_before is not None

    port.navigate_console(first.upper.surface_uuid, "http://127.0.0.1:8787/login")
    # Still the console origin -- confirm a mere path change is NOT
    # treated as a drift (sanity check before the real drift below).
    unaffected = await owner.ensure()
    assert unaffected.outcome == "adopted"
    assert unaffected.upper == first.upper

    port.navigate_console(first.upper.surface_uuid, "http://127.0.0.1:9999/")

    recovered = await owner.ensure()

    assert recovered.outcome == "console_restored"
    assert recovered.workspace_uuid == first.workspace_uuid
    # The coordinator pane and its durable session are untouched.
    assert recovered.lower == first.lower
    assert port.respawns == []
    # The OLD (wrong-origin) browser surface was closed -- it is ours.
    live_surfaces = {
        pane.surface_uuid
        for pane in port.workspaces[first.workspace_uuid].panes
    }
    assert first.upper.surface_uuid not in live_surfaces
    assert recovered.upper.surface_uuid in live_surfaces
    # No new workspace was ever created.
    assert len(port.workspaces) == 1
    assert len(port.created) == 1

    binding_after = bindings.active_orchestrator()
    assert binding_after is not None
    assert binding_after.binding_id == binding_before.binding_id
    assert binding_after.generation == binding_before.generation
    assert binding_after.surface_uuid == recovered.upper.surface_uuid

    kinds = await port.workspace_surfaces(recovered.workspace_uuid)
    console_kind = next(
        row
        for row in kinds
        if row.surface_uuid == recovered.upper.surface_uuid
    )
    assert console_kind.kind == "browser"
    assert console_kind.url == CONSOLE_URL

    settled = await owner.ensure()
    assert settled.outcome == "adopted"
    assert settled.upper == recovered.upper


# ---------------------------------------------------------------------------
# Item 4: legacy two-terminal layout (upper = bare shell / old dashboard
# lineage) migrates to browser+coordinator without closing the
# coordinator or an unrelated extra pane.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_bare_shell_terminal_migrates_and_tolerates_an_extra_pane(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    # Seed the historical two-TERMINAL layout directly: this database
    # has never called create_console_workspace, exactly the shape a
    # pre-INFRA-341 binding leaves behind.
    upper, lower = await port.create_two_pane_workspace(
        title=f"Orchestrator {MARKER}",
        cwd=REPO_ROOT,
        upper_command=(
            "uv run hermes-orchestrator --repo-root /repo/orchestrator "
            "--state-dir /state/orchestrator dashboard --interval 10"
        ),
        lower_command=HERMES_COMMAND,
    )
    # The legacy upper pane is now a bare shell (its dashboard process
    # exited) -- safe to close during migration.
    port.kill_process(upper.surface_uuid)
    # An operator's own unrelated pane in the SAME workspace: must
    # survive the migration untouched.
    extra_pane = FakePane(port._next("pane"), port._next("surf"), ["zsh", "vim"])
    port._assign_pids(extra_pane)
    port.workspaces[upper.workspace_uuid].panes.append(extra_pane)

    bindings.bind_orchestrator(upper, session_id="orch")
    owner = _lifecycle(port, bindings)

    migrated = await owner.ensure()

    assert migrated.outcome == "migrated_terminal_dashboard"
    assert migrated.workspace_uuid == upper.workspace_uuid
    # The coordinator pane is untouched -- found by lineage, never
    # respawned.
    assert migrated.lower == lower
    assert port.respawns == []

    live_surfaces = {
        pane.surface_uuid for pane in port.workspaces[upper.workspace_uuid].panes
    }
    assert upper.surface_uuid not in live_surfaces  # legacy terminal closed
    assert extra_pane.surface_uuid in live_surfaces  # unrelated pane survives
    assert lower.surface_uuid in live_surfaces

    kinds = await port.workspace_surfaces(migrated.workspace_uuid)
    console_kind = next(
        row for row in kinds if row.surface_uuid == migrated.upper.surface_uuid
    )
    assert console_kind.kind == "browser"
    assert console_kind.url == CONSOLE_URL

    binding = bindings.active_orchestrator()
    assert binding is not None
    assert binding.surface_uuid == migrated.upper.surface_uuid
    # No new workspace was ever created -- only the initial seed call.
    assert len(port.created) == 1

    # Idempotent: the next ensure is a pure adoption.
    settled = await owner.ensure()
    assert settled.outcome == "adopted"
    assert settled.upper == migrated.upper
    assert settled.lower == migrated.lower


@pytest.mark.asyncio
async def test_legacy_dashboard_lineage_terminal_also_migrates(
    bindings: CmuxSurfaceBindings,
) -> None:
    """The other legacy shape: the upper terminal still runs the
    retired ``hermes-orchestrator dashboard`` process (not yet dead) --
    still safe to close (nothing but that single-purpose entry), and
    migration proceeds identically."""

    port = FakeWorkspacePort()
    upper, lower = await port.create_two_pane_workspace(
        title=f"Orchestrator {MARKER}",
        cwd=REPO_ROOT,
        upper_command=(
            "uv run hermes-orchestrator --repo-root /repo/orchestrator "
            "--state-dir /state/orchestrator dashboard --interval 10"
        ),
        lower_command=HERMES_COMMAND,
    )
    bindings.bind_orchestrator(upper, session_id="orch")
    owner = _lifecycle(port, bindings)

    migrated = await owner.ensure()

    assert migrated.outcome == "migrated_terminal_dashboard"
    assert migrated.lower == lower
    assert upper.surface_uuid not in {
        pane.surface_uuid for pane in port.workspaces[upper.workspace_uuid].panes
    }


@pytest.mark.asyncio
async def test_legacy_terminal_with_unrelated_live_process_is_left_alone(
    bindings: CmuxSurfaceBindings,
) -> None:
    """A legacy upper terminal an operator is actively using for
    something else is never closed -- the console pane is only added
    alongside it."""

    port = FakeWorkspacePort()
    upper, _lower = await port.create_two_pane_workspace(
        title=f"Orchestrator {MARKER}",
        cwd=REPO_ROOT,
        upper_command=(
            "uv run hermes-orchestrator --repo-root /repo/orchestrator "
            "--state-dir /state/orchestrator dashboard --interval 10"
        ),
        lower_command=HERMES_COMMAND,
    )
    port.set_processes(upper.surface_uuid, ["zsh", "vim"], command="vim notes.md")
    bindings.bind_orchestrator(upper, session_id="orch")
    owner = _lifecycle(port, bindings)

    migrated = await owner.ensure()

    assert migrated.outcome == "migrated_terminal_dashboard"
    live_surfaces = {
        pane.surface_uuid for pane in port.workspaces[upper.workspace_uuid].panes
    }
    assert upper.surface_uuid in live_surfaces  # never closed
    assert migrated.upper.surface_uuid in live_surfaces  # console added alongside


# ---------------------------------------------------------------------------
# Item 5: crash between pane creation and the durable binding write ->
# next ensure adopts the existing console surface (zero duplicates).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crash_before_binding_write_is_recovered_without_duplication(
    bindings: CmuxSurfaceBindings, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = FakeWorkspacePort()
    owner = _lifecycle(port, bindings)
    original_bind = bindings.bind_orchestrator

    def exploding_bind(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated crash before the durable bind write")

    monkeypatch.setattr(bindings, "bind_orchestrator", exploding_bind)

    with pytest.raises(RuntimeError):
        await owner.ensure()

    # The cmux pane pair exists (the console+coordinator create
    # succeeded); the durable bind never committed.
    assert bindings.active_orchestrator() is None
    assert len(port.workspaces) == 1
    assert len(port.created) == 1

    monkeypatch.setattr(bindings, "bind_orchestrator", original_bind)
    recovered = await owner.ensure()

    assert recovered.outcome == "created"
    # No duplicate workspace or pane pair -- the crashed attempt's
    # surfaces were adopted, not recreated.
    assert len(port.workspaces) == 1
    assert len(port.created) == 1
    binding = bindings.active_orchestrator()
    assert binding is not None
    assert binding.workspace_uuid == recovered.workspace_uuid
    assert binding.surface_uuid == recovered.upper.surface_uuid

    # Idempotent from here on.
    settled = await owner.ensure()
    assert settled.outcome == "adopted"
    assert settled.workspace_uuid == recovered.workspace_uuid


# ---------------------------------------------------------------------------
# Item 6: owner restart adopts exactly once.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_restart_over_the_console_workspace_adopts_exactly_once(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    first_owner = OrchestratorWorkspaceOwner(_lifecycle(port, bindings))
    started = await first_owner.start()
    assert started is not None

    second_owner = OrchestratorWorkspaceOwner(_lifecycle(port, bindings))
    adopted = await second_owner.start()

    assert adopted is not None
    assert adopted.outcome == "adopted"
    assert adopted.workspace_uuid == started.workspace_uuid
    assert adopted.upper == started.upper
    assert len(port.created) == 1
    assert len(port.workspaces) == 1


# ---------------------------------------------------------------------------
# Item 7: durable intent -- ensure() never starts services and never
# writes system_operating_state or project_pauses.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ensure_never_writes_operating_state_or_project_pauses(
    bindings: CmuxSurfaceBindings, database: Database
) -> None:
    port = FakeWorkspacePort()
    owner = _lifecycle(port, bindings)

    def counts() -> tuple[int, int]:
        return (
            database.scalar("SELECT count(*) FROM system_operating_state"),
            database.scalar("SELECT count(*) FROM project_pauses"),
        )

    before = counts()
    await owner.ensure()
    await owner.ensure()  # idempotent adopt too
    after = counts()

    assert before == after


# ---------------------------------------------------------------------------
# CONSOLE_ROLE / LOWER_ROLE stay the two only roles inspect_workspace
# ever reports for this lifecycle.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_console_and_lower_roles_are_ever_reported(
    bindings: CmuxSurfaceBindings,
) -> None:
    from hermes_orchestrator.orchestrator_workspace import inspect_workspace

    port = FakeWorkspacePort()
    owner = _lifecycle(port, bindings)
    state = await owner.ensure()

    inspection = await inspect_workspace(owner, state)

    assert {row["role"] for row in inspection["surfaces"]} == {
        CONSOLE_ROLE,
        LOWER_ROLE,
    }


# ---------------------------------------------------------------------------
# Sol correction a2dcdd61 packet 3: console restore across the
# external-effect boundary. ``_restore_console`` performed the external
# cmux open BEFORE ``rebind_surface`` and recorded no durable
# intent/result -- forcing ``rebind_surface`` to raise right after
# ``open_console_surface`` succeeded left the new browser live while the
# binding still named the closed/replaced surface, so the next ensure
# opened yet ANOTHER one. Recovery is now two-phase (see
# ``_restore_console``'s own docstring): scan for an already-live
# unbound browser at the console origin FIRST (adopt it, no cmux
# mutation), and only when none exists journal a durable
# ``external_effects`` open-intent BEFORE the cmux open, completing it
# in the SAME transaction as the durable rebind.
# ---------------------------------------------------------------------------


def _console_effect_rows(database: Database) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT adapter, operation, target, state FROM external_effects "
        "WHERE adapter = 'orchestrator_console'"
    ).fetchall()
    return [dict(row) for row in rows]


@pytest.mark.asyncio
async def test_ordinary_missing_console_restore_journals_intent_then_completion(
    bindings: CmuxSurfaceBindings, database: Database
) -> None:
    port = FakeWorkspacePort()
    owner = _lifecycle(port, bindings)
    first = await owner.ensure()
    await port.close_surface(first.upper)

    recovered = await owner.ensure()

    assert recovered.outcome == "console_restored"
    kinds = await port.workspace_surfaces(recovered.workspace_uuid)
    assert len([row for row in kinds if row.kind == "browser"]) == 1

    rows = _console_effect_rows(database)
    assert len(rows) == 1
    assert rows[0]["operation"] == "open_console"
    assert rows[0]["target"] == recovered.workspace_uuid
    assert rows[0]["state"] == "completed"


@pytest.mark.asyncio
async def test_missing_console_crash_between_open_and_rebind_is_recovered_by_adopt(
    bindings: CmuxSurfaceBindings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakeWorkspacePort()
    owner = _lifecycle(port, bindings)
    first = await owner.ensure()
    await port.close_surface(first.upper)

    original_rebind = bindings.rebind_surface
    attempts = {"n": 0}

    def exploding_rebind(*args: object, **kwargs: object) -> object:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("simulated crash after open, before rebind")
        return original_rebind(*args, **kwargs)  # type: ignore[misc]

    monkeypatch.setattr(bindings, "rebind_surface", exploding_rebind)

    with pytest.raises(RuntimeError):
        await owner.ensure()

    # The cmux open succeeded (an orphan browser is now live); the
    # durable rebind never committed -- the binding still names the
    # OLD (now-closed) console surface, same generation.
    crashed_binding = bindings.active_orchestrator()
    assert crashed_binding is not None
    assert crashed_binding.surface_uuid == first.upper.surface_uuid
    rows = _console_effect_rows(database)
    assert len(rows) == 1
    assert rows[0]["state"] == "pending"
    kinds = await port.workspace_surfaces(first.workspace_uuid)
    assert len([row for row in kinds if row.kind == "browser"]) == 1

    monkeypatch.setattr(bindings, "rebind_surface", original_rebind)
    recovered = await owner.ensure()

    assert recovered.outcome == "console_restored"
    assert recovered.lower == first.lower
    assert port.respawns == []
    # Exactly one console pane -- the orphan was ADOPTED, never
    # duplicated: no second ``open_console_surface`` call happened.
    kinds = await port.workspace_surfaces(recovered.workspace_uuid)
    assert len([row for row in kinds if row.kind == "browser"]) == 1
    assert len(port.workspaces) == 1

    binding_after = bindings.active_orchestrator()
    assert binding_after is not None
    assert binding_after.binding_id == crashed_binding.binding_id
    assert binding_after.generation == crashed_binding.generation
    assert (
        database.scalar(
            "SELECT count(*) FROM cmux_surface_bindings WHERE state = 'active'"
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM cmux_surface_bindings WHERE binding_id = ?",
            (binding_after.binding_id,),
        )
        == 1
    )
    rows_after = _console_effect_rows(database)
    assert len(rows_after) == 1
    assert rows_after[0]["state"] == "completed"

    # Idempotent from here on.
    settled = await owner.ensure()
    assert settled.outcome == "adopted"
    assert settled.upper == recovered.upper


@pytest.mark.asyncio
async def test_wrong_origin_crash_between_open_and_rebind_is_recovered_by_adopt(
    bindings: CmuxSurfaceBindings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakeWorkspacePort()
    owner = _lifecycle(port, bindings)
    first = await owner.ensure()
    port.navigate_console(first.upper.surface_uuid, "http://127.0.0.1:9999/")

    original_rebind = bindings.rebind_surface
    attempts = {"n": 0}

    def exploding_rebind(*args: object, **kwargs: object) -> object:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("simulated crash after open, before rebind")
        return original_rebind(*args, **kwargs)  # type: ignore[misc]

    monkeypatch.setattr(bindings, "rebind_surface", exploding_rebind)

    with pytest.raises(RuntimeError):
        await owner.ensure()

    # The OLD wrong-origin browser was NEVER closed (packet 3: closing
    # happens only after the new console is durably bound) -- so both
    # it and the freshly-opened orphan are live right now.
    kinds = await port.workspace_surfaces(first.workspace_uuid)
    browsers = [row for row in kinds if row.kind == "browser"]
    assert len(browsers) == 2
    assert first.upper.surface_uuid in {row.surface_uuid for row in browsers}

    monkeypatch.setattr(bindings, "rebind_surface", original_rebind)
    recovered = await owner.ensure()

    assert recovered.outcome == "console_restored"
    assert recovered.lower == first.lower
    # Exactly one console pane survives: the orphan was adopted and
    # the old wrong-origin browser was closed only after.
    kinds = await port.workspace_surfaces(recovered.workspace_uuid)
    browsers = [row for row in kinds if row.kind == "browser"]
    assert len(browsers) == 1
    assert first.upper.surface_uuid not in {row.surface_uuid for row in browsers}
    assert len(port.workspaces) == 1

    binding_after = bindings.active_orchestrator()
    assert binding_after is not None
    assert (
        database.scalar(
            "SELECT count(*) FROM cmux_surface_bindings WHERE state = 'active'"
        )
        == 1
    )
    rows_after = _console_effect_rows(database)
    assert len(rows_after) == 1
    assert rows_after[0]["state"] == "completed"


@pytest.mark.asyncio
async def test_legacy_migration_crash_between_open_and_rebind_is_recovered_by_adopt(
    bindings: CmuxSurfaceBindings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakeWorkspacePort()
    upper, lower = await port.create_two_pane_workspace(
        title=f"Orchestrator {MARKER}",
        cwd=REPO_ROOT,
        upper_command=(
            "uv run hermes-orchestrator --repo-root /repo/orchestrator "
            "--state-dir /state/orchestrator dashboard --interval 10"
        ),
        lower_command=HERMES_COMMAND,
    )
    port.kill_process(upper.surface_uuid)  # bare shell: safe to close
    bindings.bind_orchestrator(upper, session_id="orch")
    owner = _lifecycle(port, bindings)

    original_rebind = bindings.rebind_surface
    attempts = {"n": 0}

    def exploding_rebind(*args: object, **kwargs: object) -> object:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("simulated crash after open, before rebind")
        return original_rebind(*args, **kwargs)  # type: ignore[misc]

    monkeypatch.setattr(bindings, "rebind_surface", exploding_rebind)

    with pytest.raises(RuntimeError):
        await owner.ensure()

    # The old legacy terminal was NEVER closed (packet 3: the close
    # stays after the new console is bound) -- still live, alongside
    # the freshly-opened orphan browser.
    live_surfaces = {
        pane.surface_uuid for pane in port.workspaces[upper.workspace_uuid].panes
    }
    assert upper.surface_uuid in live_surfaces
    kinds = await port.workspace_surfaces(upper.workspace_uuid)
    assert len([row for row in kinds if row.kind == "browser"]) == 1

    monkeypatch.setattr(bindings, "rebind_surface", original_rebind)
    recovered = await owner.ensure()

    assert recovered.outcome == "migrated_terminal_dashboard"
    assert recovered.lower == lower
    assert port.respawns == []
    live_surfaces = {
        pane.surface_uuid for pane in port.workspaces[upper.workspace_uuid].panes
    }
    assert upper.surface_uuid not in live_surfaces  # legacy terminal closed
    assert lower.surface_uuid in live_surfaces
    kinds = await port.workspace_surfaces(recovered.workspace_uuid)
    assert len([row for row in kinds if row.kind == "browser"]) == 1

    rows_after = _console_effect_rows(database)
    assert len(rows_after) == 1
    assert rows_after[0]["state"] == "completed"


@pytest.mark.asyncio
async def test_two_unbound_matching_browsers_refuse_without_opening_another(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = _lifecycle(port, bindings)
    first = await owner.ensure()
    await port.close_surface(first.upper)

    # Two independent orphan-shaped browsers at the console origin --
    # never guessed between.
    workspace = port.workspaces[first.workspace_uuid]
    orphan_one = FakePane(
        port._next("pane"), port._next("surf"), [], kind="browser", url=CONSOLE_URL
    )
    orphan_two = FakePane(
        port._next("pane"), port._next("surf"), [], kind="browser", url=CONSOLE_URL
    )
    workspace.panes.extend([orphan_one, orphan_two])

    with pytest.raises(WorkspaceRefused) as excinfo:
        await owner.ensure()
    assert excinfo.value.reason == "orchestrator_console_ambiguous_unbound_browsers"

    # Nothing opened, nothing closed, the binding untouched.
    assert len(port.created) == 1
    kinds = await port.workspace_surfaces(first.workspace_uuid)
    assert len([row for row in kinds if row.kind == "browser"]) == 2
    binding = bindings.active_orchestrator()
    assert binding is not None
    assert binding.surface_uuid == first.upper.surface_uuid
    live_surfaces = {
        pane.surface_uuid for pane in port.workspaces[first.workspace_uuid].panes
    }
    assert first.lower.surface_uuid in live_surfaces
