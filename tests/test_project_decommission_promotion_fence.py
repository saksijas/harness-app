"""INFRA-331 Sol correction 91985f59 (packet 1): every supported
transition that makes a cmux workspace binding ACTIVE must refuse inside
its write transaction while that workspace still has a pending
``project_decommission`` external-close effect, and a successful close
settlement must never mark the receipt/effect closed when the expected
residual->closed durable transition did not actually happen.

These tests drive the real fence (``_write_transition``'s
``_refuse_fenced_workspace`` check for ``state == "active"``) and the
real settlement CAS (``_apply_resource_transition`` /``_record_step``)
against the live schema, with no mocking of either boundary.

* :func:`CmuxSurfaceBindings.activate_residual` and
  :func:`CmuxSurfaceBindings.swap_within` -- the two residual->active
  promotion paths besides bind/rebind -- both refuse atomically (zero
  writes, no journaled event) while a decommission close is in flight
  on the exact workspace being promoted.
* An adversarial write that reactivates a residual binding WHILE its
  decommission close is executing makes the awaited effect's own
  residual->closed CAS miss; the close settlement then downgrades the
  outcome to ``uncertain`` instead of ``closed``, leaves the receipt
  item unclosed, and leaves the ``external_effects`` fence row
  ``pending`` -- never ``completed`` -- so the fence keeps holding.
"""

# ruff: noqa: F811 -- the ``database`` fixture is imported by name so
# pytest can see it; every test/helper function's same-named parameter
# is that fixture request, not a real redefinition.

from __future__ import annotations

import asyncio

import pytest

from hermes_orchestrator.cmux_surfaces import CmuxBindingConflict, CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from tests.test_project_decommission import (
    NOW,
    _decommission,
    _event_types,
    database,  # noqa: F401
    seed_empty_duo,
)
from tests.test_project_decommission_external import (
    _binding_state,
    _Blocking,
    _external_items,
    _FakeArchiver,
    _FakeChannelLaunch,
    _fence_rows,
    _replay,
)


@pytest.mark.asyncio
async def test_activate_residual_is_refused_while_the_close_is_in_flight(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    blocking = _Blocking()
    first = asyncio.create_task(
        _replay(
            database,
            duo,
            workspace_closer=blocking,
            archive_task=_FakeArchiver(),
            channel_launch=_FakeChannelLaunch(),
        )
    )
    await blocking.entered.wait()

    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    with pytest.raises(CmuxBindingConflict, match="close in flight"):
        bindings.activate_residual(duo.surface_binding_id)
    assert _binding_state(database, duo.surface_binding_id) == "residual"
    assert "cmux_binding.bound" not in _event_types(
        database, aggregate_id=duo.surface_binding_id
    )

    blocking.gate.set()
    outcome = await first
    assert outcome.state == "closed"
    assert _binding_state(database, duo.surface_binding_id) == "closed"
    assert (f"cmux_workspace:{duo.workspace_uuid}", "completed", True) in _fence_rows(
        database
    )


@pytest.mark.asyncio
async def test_swap_within_is_refused_while_the_close_is_in_flight(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    blocking = _Blocking()
    first = asyncio.create_task(
        _replay(
            database,
            duo,
            workspace_closer=blocking,
            archive_task=_FakeArchiver(),
            channel_launch=_FakeChannelLaunch(),
        )
    )
    await blocking.entered.wait()

    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    staged_id = "staged-swap"
    incumbent_id = "incumbent-swap"
    with database.transaction() as connection:
        # A staged residual takeover binding named on the SAME (fenced)
        # workspace as the decommissioned duo's own residual binding --
        # inserted behind the writers' backs, exactly like the
        # adversarial rebinding scenarios in
        # tests/test_project_decommission_external.py.
        connection.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, "
            "project_key, cell_id, session_id, profile_alias, "
            "workspace_uuid, surface_uuid, generation, state, created_at, "
            "updated_at) VALUES (?, 'lead', ?, ?, ?, ?, ?, ?, 1, "
            "'residual', ?, ?)",
            (
                staged_id,
                duo.project_key,
                duo.cell_id,
                duo.session_id,
                duo.profile_alias,
                duo.workspace_uuid,
                "surface-staged-swap",
                NOW,
                NOW,
            ),
        )
        connection.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, "
            "project_key, cell_id, session_id, profile_alias, "
            "workspace_uuid, surface_uuid, generation, state, created_at, "
            "updated_at) VALUES (?, 'lead', ?, ?, ?, ?, ?, ?, 1, "
            "'active', ?, ?)",
            (
                incumbent_id,
                duo.project_key,
                duo.cell_id,
                duo.session_id,
                duo.profile_alias,
                "ws-incumbent-swap",
                "surface-incumbent-swap",
                NOW,
                NOW,
            ),
        )

    staged = bindings.get(staged_id)
    incumbent = bindings.get(incumbent_id)
    with (
        pytest.raises(CmuxBindingConflict, match="close in flight"),
        database.transaction() as connection,
    ):
        bindings.swap_within(connection, staged=staged, incumbent=incumbent, stamp=NOW)
    # The whole transaction was refused atomically: neither row moved.
    assert _binding_state(database, incumbent_id) == "active"
    assert _binding_state(database, staged_id) == "residual"

    blocking.gate.set()
    outcome = await first
    assert outcome.state == "closed"
    assert _binding_state(database, duo.surface_binding_id) == "closed"


@pytest.mark.asyncio
async def test_close_settlement_is_uncertain_when_the_residual_cas_misses(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    blocking = _Blocking()
    first = asyncio.create_task(
        _replay(
            database,
            duo,
            workspace_closer=blocking,
            archive_task=_FakeArchiver(),
            channel_launch=_FakeChannelLaunch(),
        )
    )
    await blocking.entered.wait()

    # The adversarial replay from the Sol finding: something reactivates
    # the binding directly, behind every writer's back, while the close
    # is still executing outside any transaction.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE cmux_surface_bindings SET state = 'active', "
            "updated_at = ? WHERE binding_id = ?",
            (NOW, duo.surface_binding_id),
        )

    blocking.gate.set()
    outcome = await first

    assert outcome.state != "closed"
    items = _external_items(database, duo.project_key)
    assert items["cmux_surface"]["state"] == "uncertain"
    assert "binding_state:active" in items["cmux_surface"]["detail"]
    # The resource was left exactly as the adversarial write made it --
    # the settlement never touched it further.
    assert _binding_state(database, duo.surface_binding_id) == "active"
    # The fence row was never marked completed: it still holds. The
    # external call has returned, however, so it is no longer reported
    # in flight; that lets a same-process retry resume after the durable
    # ownership state is repaired.
    assert (f"cmux_workspace:{duo.workspace_uuid}", "pending", False) in _fence_rows(
        database
    )
    assert not any(
        target == f"cmux_workspace:{duo.workspace_uuid}" and state == "completed"
        for target, state, _ in _fence_rows(database)
    )

    with database.transaction() as connection:
        connection.execute(
            "UPDATE cmux_surface_bindings SET state = 'residual', "
            "updated_at = ? WHERE binding_id = ?",
            (NOW, duo.surface_binding_id),
        )
    retry = await _replay(
        database,
        duo,
        workspace_closer=blocking,
        archive_task=_FakeArchiver(),
        channel_launch=_FakeChannelLaunch(),
    )

    assert retry.state == "closed"
    assert blocking.calls == [duo.workspace_uuid, duo.workspace_uuid]
    assert _binding_state(database, duo.surface_binding_id) == "closed"
