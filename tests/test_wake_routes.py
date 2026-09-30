"""INFRA-181: prove-then-deliver wake transport to the live Hermes pane.

The transport must never type an envelope on a guess: exactly one live
workspace carrying this lifecycle's marker, the console browser
surface (proven by kind+origin, INFRA-341) excluded from candidacy,
and exactly one of the REMAINING surfaces proving the Hermes role via
the SAME role_proof/lower_expectation/observed_table machinery the
lifecycle already uses for its own adopt/recover reconciliation.
Anything else -- no workspace, more than one candidate workspace, a
lineage mismatch, or an ambiguous pair of non-console panes both
proving the role -- fails closed: no delivery, and the caller
(LeadWakeDelivery) leaves the wake pending. INFRA-341 also drops the
historical "exactly two panes" gate: an arbitrary number of extra
tolerated (operator/unrelated) panes, or even a missing console pane,
never blocks delivery as long as the coordinator is unambiguous.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from hermes_orchestrator.cmux import CmuxError, CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_wakes import TerminalWake
from hermes_orchestrator.orchestrator_workspace import (
    OrchestratorWorkspaceLifecycle,
    hermes_pane_command,
)
from hermes_orchestrator.wake_routes import OrchestratorSurfaceWakeTransport
from tests.test_orchestrator_workspace import FakePane, FakeWorkspacePort

REPO_ROOT = Path("/repo/orchestrator")
STATE_DIR = Path("/state/orchestrator")
HERMES_COMMAND = hermes_pane_command("orch")

WAKE = TerminalWake(
    wake_id="0123456789abcdef0123456789abcdef",
    schema_version=1,
    project_key="demo",
    issue_id="INFRA-181",
    cell_id="cell-1",
    session_id="11111111-1111-4111-8111-111111111111",
    profile_alias="max-a",
    turn_key="evt-1",
    kind="completed",
    reason="turn_completed",
    reset_at=None,
    state="pending",
    created_at="2026-08-28T12:00:00+00:00",
    delivered_at=None,
)


@dataclass
class DeliveringCmux:
    """Structural stand-in for the full CmuxControlPort: delivery only."""

    calls: list[tuple[CmuxSurfaceRef, str]] = field(default_factory=list)
    raises: Exception | None = None

    async def deliver_intake_envelope(
        self, ref: CmuxSurfaceRef, envelope: str
    ) -> None:
        if self.raises is not None:
            raise self.raises
        self.calls.append((ref, envelope))


@pytest.fixture
def database(tmp_path: Path) -> Database:
    opened = Database.open(tmp_path / "state.db")
    yield opened
    opened.close()


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    return CmuxSurfaceBindings(database=database, events=EventStore(database))


def build_lifecycle(
    port: FakeWorkspacePort, bindings: CmuxSurfaceBindings
) -> OrchestratorWorkspaceLifecycle:
    return OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
    )


async def _live_lifecycle(
    bindings: CmuxSurfaceBindings,
) -> tuple[OrchestratorWorkspaceLifecycle, FakeWorkspacePort, object]:
    port = FakeWorkspacePort()
    lifecycle = build_lifecycle(port, bindings)
    state = await lifecycle.ensure()
    assert state.outcome == "created"
    return lifecycle, port, state


@pytest.mark.asyncio
async def test_delivers_to_the_one_proven_live_lower_pane(
    bindings: CmuxSurfaceBindings,
) -> None:
    lifecycle, _port, state = await _live_lifecycle(bindings)
    cmux = DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(lifecycle, cmux)

    consumer_ref = await transport(WAKE)

    assert cmux.calls == [
        (
            CmuxSurfaceRef(
                workspace_uuid=state.workspace_uuid,
                surface_uuid=state.lower.surface_uuid,
            ),
            f"HERMES_LEAD_WAKE {WAKE.wake_id}\n",
        )
    ]
    assert consumer_ref == (
        f"cmux:{state.workspace_uuid}/{state.lower.surface_uuid}:orch"
    )


@pytest.mark.asyncio
async def test_delivers_to_the_reconciled_configured_identity_after_a_legacy_binding(
    bindings: CmuxSurfaceBindings,
) -> None:
    """Reviewer correction 2dc3c5a3, packet 1's wake-consumer proof:
    once a SECOND lifecycle with a newly configured identity reconciles
    an existing legacy binding (INFRA-287's ``ensure()`` correction),
    ``OrchestratorSurfaceWakeTransport`` -- built against that SAME
    reconciled lifecycle -- resolves and delivers into the reconciled
    workspace's lower pane, never the stale legacy one."""

    port = FakeWorkspacePort()
    legacy = build_lifecycle(port, bindings)
    legacy_state = await legacy.ensure()
    assert legacy_state.outcome == "created"

    reconciled = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="new-name",
        title="New Title",
        session_name="new-session",
        lineage=port,
    )
    reconciled_state = await reconciled.ensure()
    assert reconciled_state.outcome == "identity_reconciled"
    assert reconciled_state.workspace_uuid != legacy_state.workspace_uuid

    cmux = DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(reconciled, cmux)

    consumer_ref = await transport(WAKE)

    assert cmux.calls == [
        (
            CmuxSurfaceRef(
                workspace_uuid=reconciled_state.workspace_uuid,
                surface_uuid=reconciled_state.lower.surface_uuid,
            ),
            f"HERMES_LEAD_WAKE {WAKE.wake_id}\n",
        )
    ]
    assert consumer_ref == (
        f"cmux:{reconciled_state.workspace_uuid}/"
        f"{reconciled_state.lower.surface_uuid}:new-session"
    )


@pytest.mark.asyncio
async def test_wrong_explicit_session_name_fails_closed(
    bindings: CmuxSurfaceBindings,
) -> None:
    lifecycle, _port, _state = await _live_lifecycle(bindings)
    cmux = DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(
        lifecycle, cmux, session_name="explicit-name"
    )

    assert await transport(WAKE) is None
    assert cmux.calls == []


@pytest.mark.asyncio
async def test_no_live_workspace_fails_closed(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    lifecycle = build_lifecycle(port, bindings)
    cmux = DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(lifecycle, cmux)

    assert await transport(WAKE) is None
    assert cmux.calls == []


@pytest.mark.asyncio
async def test_two_candidate_workspaces_fail_closed(
    bindings: CmuxSurfaceBindings,
) -> None:
    lifecycle, port, state = await _live_lifecycle(bindings)
    # A second, unrelated workspace happens to carry the same marker
    # token: which one is live is genuinely ambiguous.
    marker_title = port.workspaces[state.workspace_uuid].title
    port.seed_workspace(marker_title)
    cmux = DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(lifecycle, cmux)

    assert await transport(WAKE) is None
    assert cmux.calls == []


@pytest.mark.asyncio
async def test_a_dead_or_wrong_lower_pane_fails_closed(
    bindings: CmuxSurfaceBindings,
) -> None:
    lifecycle, port, state = await _live_lifecycle(bindings)
    port.kill_process(state.lower.surface_uuid)
    cmux = DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(lifecycle, cmux)

    assert await transport(WAKE) is None
    assert cmux.calls == []


@pytest.mark.asyncio
async def test_forcing_hermes_lineage_onto_the_console_pane_is_still_excluded(
    bindings: CmuxSurfaceBindings,
) -> None:
    """INFRA-341: the console browser surface is excluded from
    coordinator candidacy by kind+origin, never by process content --
    even if it somehow carried Hermes-looking processes, it is not a
    candidate, so delivery still proceeds to the real coordinator
    unambiguously."""

    lifecycle, port, state = await _live_lifecycle(bindings)
    port.set_processes(
        state.upper.surface_uuid, ["zsh", "hermes"], command=HERMES_COMMAND
    )
    cmux = DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(lifecycle, cmux)

    consumer_ref = await transport(WAKE)

    assert cmux.calls == [
        (
            CmuxSurfaceRef(
                workspace_uuid=state.workspace_uuid,
                surface_uuid=state.lower.surface_uuid,
            ),
            f"HERMES_LEAD_WAKE {WAKE.wake_id}\n",
        )
    ]
    assert consumer_ref == (
        f"cmux:{state.workspace_uuid}/{state.lower.surface_uuid}:orch"
    )


@pytest.mark.asyncio
async def test_two_non_console_panes_both_proving_the_role_fail_closed(
    bindings: CmuxSurfaceBindings,
) -> None:
    """Genuine ambiguity, from a SECOND non-console terminal surface
    that also proves the exact Hermes lineage -- never guessed."""

    lifecycle, port, state = await _live_lifecycle(bindings)
    impostor = FakePane(
        port._next("pane"),
        port._next("surf"),
        ["zsh", "hermes"],
        command=HERMES_COMMAND,
    )
    port._assign_pids(impostor)
    port.workspaces[state.workspace_uuid].panes.append(impostor)
    cmux = DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(lifecycle, cmux)

    assert await transport(WAKE) is None
    assert cmux.calls == []


@pytest.mark.asyncio
async def test_extra_tolerated_pane_still_delivers_to_the_coordinator(
    bindings: CmuxSurfaceBindings,
) -> None:
    """INFRA-341: three surfaces -- the console browser, the
    coordinator, and an unrelated/operator terminal pane -- deliver
    correctly: the extra pane never proves the Hermes role, so it
    never creates ambiguity."""

    lifecycle, port, state = await _live_lifecycle(bindings)
    extra = FakePane(port._next("pane"), port._next("surf"), ["zsh", "vim"])
    port._assign_pids(extra)
    port.workspaces[state.workspace_uuid].panes.append(extra)
    cmux = DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(lifecycle, cmux)

    consumer_ref = await transport(WAKE)

    assert cmux.calls == [
        (
            CmuxSurfaceRef(
                workspace_uuid=state.workspace_uuid,
                surface_uuid=state.lower.surface_uuid,
            ),
            f"HERMES_LEAD_WAKE {WAKE.wake_id}\n",
        )
    ]
    assert consumer_ref == (
        f"cmux:{state.workspace_uuid}/{state.lower.surface_uuid}:orch"
    )


@pytest.mark.asyncio
async def test_missing_console_pane_still_delivers_to_the_coordinator(
    bindings: CmuxSurfaceBindings,
) -> None:
    """The wake path never depends on the console pane existing --
    only on unambiguously identifying the coordinator among whatever
    surfaces remain."""

    lifecycle, port, state = await _live_lifecycle(bindings)
    port.drop_pane(state.workspace_uuid, state.upper.surface_uuid)
    cmux = DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(lifecycle, cmux)

    consumer_ref = await transport(WAKE)

    assert consumer_ref == (
        f"cmux:{state.workspace_uuid}/{state.lower.surface_uuid}:orch"
    )


@pytest.mark.asyncio
async def test_a_cmux_error_finding_the_workspace_fails_closed(
    bindings: CmuxSurfaceBindings,
) -> None:
    lifecycle, port, _state = await _live_lifecycle(bindings)

    async def explode(*, title_marker: str) -> frozenset[str]:
        raise CmuxError("unreachable")

    port.find_workspace_uuids = explode  # type: ignore[method-assign]
    cmux = DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(lifecycle, cmux)

    assert await transport(WAKE) is None
    assert cmux.calls == []


@pytest.mark.asyncio
async def test_a_cmux_error_delivering_the_envelope_fails_closed(
    bindings: CmuxSurfaceBindings,
) -> None:
    lifecycle, _port, _state = await _live_lifecycle(bindings)
    cmux = DeliveringCmux(raises=CmuxError("send failed"))
    transport = OrchestratorSurfaceWakeTransport(lifecycle, cmux)

    assert await transport(WAKE) is None
