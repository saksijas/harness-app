"""INFRA-419 x INFRA-397: the re-offer packet, dispatched at a NEW channel
generation to the seat that replaced the submitting one, gets its own
wake -- reached through production exactly as ``test_reviewer_seat_flip``
reaches the re-offer itself."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hermes_orchestrator.cli import _run_daemon
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_intake import ManualIntakeSignal
from hermes_orchestrator.seat_packet_wakes import SeatPacketWakes
from tests.integration.test_seat_packet_wake import (
    PANE,
    PanePort,
    channel_delivers,
    stop_hook,
)
from tests.seat_review_flow import SeatShapedFlow
from tests.test_reviewer_seat_flip import (  # noqa: F401  (fixtures)
    PROJECT,
    REVIEWER_PROFILE,
    REVIEWER_SESSION_2,
    SEAT_CELL,
    _admit_through_production,
    _codex_is_gone,
    _packets,
    _register,
    _seat,
    flow,
    repo,
    settings,
)
from tests.test_supervisor import FakeService


def _tick(harness: SeatShapedFlow, port: PanePort) -> None:
    bindings = CmuxSurfaceBindings(
        database=harness.database, events=EventStore(harness.database)
    )
    asyncio.run(
        _run_daemon(
            FakeService(),
            once=True,
            interval=60,
            merge_flow=harness.flow(),
            projects=(PROJECT,),
            database=harness.database,
            seat_packet_wakes=SeatPacketWakes(
                database=harness.database,
                bindings=bindings,
                signal=ManualIntakeSignal(
                    database=harness.database, bindings=bindings, port=port
                ),
            ),
        )
    )


def test_the_re_offer_packet_at_a_new_generation_wakes_the_new_seat_once(
    repo: tuple[Path, Path],  # noqa: F811
    flow: SeatShapedFlow,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _admit_through_production(repo, flow, monkeypatch, tmp_path)
    swapped = _register(
        repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
    )
    assert swapped.exit_code == 0, swapped.output
    rotated = _seat(repo, "rotate", session=REVIEWER_SESSION_2, generation=2)
    assert rotated.exit_code == 0, rotated.output
    # The managed relaunch's durable trace: the seat cell's pane.
    bindings = CmuxSurfaceBindings(
        database=flow.database, events=EventStore(flow.database)
    )
    binding = bindings.bind_lead(
        project_key=PROJECT,
        cell_id=SEAT_CELL,
        session_id=REVIEWER_SESSION_2,
        profile_alias=REVIEWER_PROFILE,
        ref=PANE,
    )
    bindings.record_classic(binding.binding_id, REVIEWER_SESSION_2)
    port = PanePort()

    # Re-offer and wake share one tick: the new seat's channel has not
    # taken the push yet, so nothing is typed into its fresh pane.
    _tick(flow, port)
    assert port.typed == []
    # The push landed and the seat's own Stop hook proved it idle.
    channel_delivers(flow)
    stop_hook(repo[1], monkeypatch, REVIEWER_SESSION_2)
    _tick(flow, port)
    _tick(flow, port)

    assert [state for state, _cell, _session in _packets(flow.database)] == [
        "received",
        "published",
    ]
    reoffered = flow.database.execute(
        "SELECT packet_id FROM seat_packets WHERE state = 'published' "
        "AND session_id = ?",
        (REVIEWER_SESSION_2,),
    ).fetchone()
    # The first packet was fetched before any wake step ever ran, so it
    # is never signalled; the re-offer is, exactly once.
    assert port.typed == [(PANE, f"HARNESS_PACKET_READY {reoffered['packet_id']}\n")]
