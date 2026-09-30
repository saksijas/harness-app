"""INFRA-419: a dispatched seat packet wakes its Reviewer seat once.

Every test drives a REAL entry point -- ``cli._run_daemon``'s maintenance
tick over the production-shaped reviewer flow, the real Stop hook
(``cli.main intake-poll``), ``cli.main intake-signal`` and ``cli.main
daemon --once`` -- with a fake cmux port behind the real
``ManualIntakeSignal`` route and the real ``CmuxSurfaceBindings`` table.

The automatic tick types only when the packet's channel event is
``published`` (the seat's channel registered: startup dialogs are past)
and the seat is proven idle by a journaled Stop; :func:`channel_delivers`
is what the hub's push leaves durable, :func:`seat_stops` is the real hook.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cli import _run_daemon, _seat_driven_merger_projects
from hermes_orchestrator.cmux import CmuxError, CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.lead_intake import ManualIntakeSignal
from hermes_orchestrator.seat_packet_wakes import SeatPacketWakes, settle_seconds
from tests.integration.test_reviewer_flow_runtime_parity import (
    FLOW_TABLES,
    ProductionShapedFlow,
    Seat,
    _retire_cell,
    candidate_sha,
    reviewer_seat,
    successor_seat,
)
from tests.test_cli import invoke
from tests.test_supervisor import FakeService

PANE = CmuxSurfaceRef(
    workspace_uuid="11111111-2222-4333-8444-555555555555",
    surface_uuid="66666666-7777-4888-8999-aaaaaaaaaaaa",
)
NEXT_PANE = CmuxSurfaceRef(
    workspace_uuid="11111111-2222-4333-8444-555555555556",
    surface_uuid="66666666-7777-4888-8999-aaaaaaaaaaab",
)


class PanePort:
    """The cmux port double: records every envelope typed into a pane."""

    def __init__(self) -> None:
        self.typed: list[tuple[CmuxSurfaceRef, str]] = []
        self.alive = True
        self.send_error: Exception | None = None
        self.read_error: Exception | None = None

    async def surface_alive(self, ref: CmuxSurfaceRef) -> bool:
        return self.alive

    async def deliver_intake_envelope(self, ref: CmuxSurfaceRef, envelope: str) -> None:
        from hermes_orchestrator.cmux import INTAKE_SIGNAL_PATTERN

        # The real adapter's last line of defence, kept by the double.
        if INTAKE_SIGNAL_PATTERN.fullmatch(envelope) is None:
            raise ValueError("only the closed intake signal grammar may be submitted")
        if self.send_error is not None:
            raise self.send_error
        self.typed.append((ref, envelope))

    async def read_screen(self, ref: CmuxSurfaceRef) -> str:
        """What the real ``CmuxCliAdapter`` read-back returns: the pane's
        visible text. The claimed delivery path resolves an unproven
        ``attempted`` row against exactly this (``ManualIntakeSignal.
        _resolve_pending_claim``), so an envelope that never reached the
        pane is never on this screen."""

        if self.read_error is not None:
            raise self.read_error
        return "".join(
            envelope for typed_ref, envelope in self.typed if typed_ref == ref
        )


def no_project_cell(flow: ProductionShapedFlow, seat: Seat) -> None:
    """A production Reviewer seat (``reviewer-seat:<project>``) has NO
    active ``project_cells`` row -- the shared harness seeds one, which
    would let the lead's own Stop-hook offer reach it."""

    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'closed' WHERE cell_id = ?",
            (seat.cell_id,),
        )


def bind_pane(
    flow: ProductionShapedFlow,
    project_key: str,
    seat: Seat,
    *,
    ref: CmuxSurfaceRef = PANE,
) -> None:
    """What a managed review-lane launch leaves durable: an active lead
    surface binding for the seat's cell, with classic-seat evidence, and
    no ``project_cells`` row."""

    no_project_cell(flow, seat)
    bindings = CmuxSurfaceBindings(database=flow.database, events=flow.events)
    binding = bindings.bind_lead(
        project_key=project_key,
        cell_id=seat.cell_id,
        session_id=seat.session_id,
        profile_alias=seat.profile_alias,
        ref=ref,
    )
    bindings.record_classic(binding.binding_id, seat.session_id)


def tick(flow: ProductionShapedFlow, port: PanePort) -> None:
    """ONE production maintenance tick, composed as the ``daemon`` command
    composes it, on a fresh daemon -- nothing survives in memory."""

    bindings = CmuxSurfaceBindings(database=flow.database, events=flow.events)
    asyncio.run(
        _run_daemon(
            FakeService(),
            once=True,
            interval=60,
            merge_flow=flow.merge_flow,
            projects=tuple(flow.settings.projects),
            database=flow.database,
            seat_driven_projects=_seat_driven_merger_projects(
                flow.settings, flow.merge_flow
            ),
            seat_packet_wakes=SeatPacketWakes(
                database=flow.database,
                bindings=bindings,
                signal=ManualIntakeSignal(
                    database=flow.database, bindings=bindings, port=port
                ),
            ),
        )
    )


def wake_events(flow: ProductionShapedFlow) -> list[tuple[str, dict[str, Any]]]:
    return [
        (str(row["event_type"]), json.loads(row["payload_json"]))
        for row in flow.rows("events", "WHERE event_type LIKE 'seat_packet.wake_%'")
    ]


def channel_delivers(flow: Any, *, seconds_ago: int = 3600) -> None:
    """What ``ChannelHub._send_event`` leaves durable once the seat's
    registered channel took the push: every pending packet event is
    ``published`` with its ``published_at``."""

    stamp = (datetime.now(UTC) - timedelta(seconds=seconds_ago)).isoformat()
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE channel_events SET state = 'published', attempts = 1, "
            "published_at = ?, updated_at = ? "
            "WHERE kind = 'HARNESS_PACKET_READY' AND state = 'pending'",
            (stamp, stamp),
        )


def stop_hook(
    state_dir: Path, monkeypatch: pytest.MonkeyPatch, session_id: str
) -> None:
    """The seat's REAL Stop hook, exactly as Claude Code runs it."""

    monkeypatch.setattr(
        sys,
        "stdin",
        StringIO(json.dumps({"session_id": session_id, "hook_event_name": "Stop"})),
    )
    result = invoke(["--state-dir", str(state_dir), "intake-poll"])
    assert result.exit_code == 0, result.stderr


def seat_stops(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch, session_id: str
) -> None:
    stop_hook(flow.state_dir, monkeypatch, session_id)


def stops(flow: ProductionShapedFlow, session_id: str) -> int:
    return len(
        flow.rows(
            "events",
            "WHERE event_type = 'lead_turn.stopped' "
            f"AND aggregate_id = '{session_id}'",
        )
    )


def seat_fetches(flow: ProductionShapedFlow) -> list[dict[str, Any]]:
    """The Reviewer runs ``packet-fetch`` for every published packet."""

    return [
        flow.world.seat.packet_fetch(str(row["session_id"]), str(row["packet_id"]))
        for row in flow.rows("seat_packets", "WHERE state = 'published'")
    ]


def listing(flow: ProductionShapedFlow, project_key: str) -> Any:
    return invoke(
        [
            "--repo-root",
            str(flow.root),
            "--state-dir",
            str(flow.state_dir),
            "wake-deliver-administrative",
            "--project",
            project_key,
            "--list-pending",
            "--json",
        ]
    )


def seat_packets_listed(flow: ProductionShapedFlow) -> list[dict[str, Any]]:
    return list(json.loads(listing(flow, "alpha").stdout)["pending"]["seat_packets"])


@pytest.fixture
def flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    harness = ProductionShapedFlow(tmp_path, {"alpha": "claude"}, monkeypatch)
    assert harness.bind_reviewer("alpha").exit_code == 0
    try:
        yield harness
    finally:
        harness.close()


def test_a_dispatched_packet_wakes_the_bound_seat_exactly_once(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = reviewer_seat("alpha")
    bind_pane(flow, "alpha", seat)
    port = PanePort()
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)

    # C1: launch, dispatch and wake share ONE maintenance tick. The pane
    # is bound and classic, but its channel has not registered (the
    # packet's event is still ``pending``): a startup dialog may be up,
    # so NOTHING is typed and NO outcome is written -- on any tick.
    tick(flow, port)
    (packet,) = flow.rows("seat_packets")
    assert packet["state"] == "published"
    assert packet["packet_id"] == packet["dispatch_key"][:32]
    unready = flow.snapshot()
    tick(flow, port)
    assert port.typed == [] and wake_events(flow) == []
    assert flow.snapshot() == unready
    (shown,) = seat_packets_listed(flow)
    assert (shown["woken"], shown["wake"]) == (
        False,
        "seat not woken: channel_not_connected",
    )

    # The channel took the push, but no Stop proves the prompt is idle.
    channel_delivers(flow)
    tick(flow, port)
    assert port.typed == [] and wake_events(flow) == []
    assert seat_packets_listed(flow)[0]["wake"] == (
        "seat not woken: seat_not_proven_idle"
    )

    # Published AND proven idle: exactly one envelope, to the seat's own
    # pane, naming exactly the packet the role contract says to fetch.
    seat_stops(flow, monkeypatch, seat.session_id)
    assert stops(flow, seat.session_id) == 1
    assert seat_packets_listed(flow)[0]["wake"] == "wake pending"
    tick(flow, port)
    assert port.typed == [(PANE, f"HARNESS_PACKET_READY {packet['packet_id']}\n")]
    assert [(kind, body["packet_id"]) for kind, body in wake_events(flow)] == [
        ("seat_packet.wake_sent", packet["packet_id"])
    ]

    # A second and a third tick (each a fresh daemon: a restart) send
    # nothing and write nothing.
    woken = flow.snapshot()
    tick(flow, port)
    tick(flow, port)
    assert len(port.typed) == 1
    assert flow.snapshot() == woken
    assert [(row["packet_id"], row["woken"], row["wake"]) for row in
            seat_packets_listed(flow)] == [(packet["packet_id"], True, "woken")]

    # The woken seat fetches; the fetched packet leaves the listing.
    (fetched,) = seat_fetches(flow)
    assert fetched["exit_code"] == 0
    assert seat_packets_listed(flow) == []


def test_a_freshly_pushed_event_is_given_its_settle_time_first(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The push itself is the wake; the typed line is only its fallback,
    after the same delay the hub's own fallback waits."""

    seat = reviewer_seat("alpha")
    bind_pane(flow, "alpha", seat)
    port = PanePort()
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    tick(flow, port)
    channel_delivers(flow, seconds_ago=5)
    seat_stops(flow, monkeypatch, seat.session_id)

    tick(flow, port)

    assert port.typed == [] and wake_events(flow) == []
    assert seat_packets_listed(flow)[0]["wake"] == (
        "seat not woken: channel_push_settling"
    )


def test_the_stop_hook_stays_inert_for_a_hand_launched_reviewer(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No surface binding: no Stop record, no typing, no outcome -- only
    the listing, which says the truth and names no command that cannot
    work."""

    seat = reviewer_seat("alpha")
    no_project_cell(flow, seat)
    port = PanePort()
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    tick(flow, port)

    seat_stops(flow, monkeypatch, seat.session_id)
    tick(flow, port)

    assert stops(flow, seat.session_id) == 0
    assert port.typed == [] and wake_events(flow) == []
    (shown,) = seat_packets_listed(flow)
    assert shown["wake"] == "seat not woken: channel_not_connected"
    assert shown["pane_bound"] is False
    assert "intake-signal" not in shown["clearing"]
    assert (
        f"`hermes-orchestrator packet-fetch --session {seat.session_id} "
        f"--packet {shown['packet_id']}`" in shown["clearing"]
    )


def test_a_re_dispatch_to_a_new_seat_is_a_new_packet_and_a_new_wake(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-dispatch has a NEW ``dispatch_key``, so it gets its own wake;
    the retired packet's wake is never repeated."""

    old, new = reviewer_seat("alpha"), successor_seat("alpha")
    bind_pane(flow, "alpha", old)
    port = PanePort()
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    tick(flow, port)
    channel_delivers(flow)
    seat_stops(flow, monkeypatch, old.session_id)
    tick(flow, port)
    (first,) = flow.rows("seat_packets")
    _retire_cell(flow, old)
    flow._seed_seat("alpha", new)
    assert flow.rotate_reviewer("alpha", new).exit_code == 0
    bind_pane(flow, "alpha", new, ref=NEXT_PANE)

    tick(flow, port)
    channel_delivers(flow)
    seat_stops(flow, monkeypatch, new.session_id)
    tick(flow, port)
    tick(flow, port)

    retired, second = flow.rows("seat_packets")
    assert (retired["packet_id"], retired["state"]) == (
        first["packet_id"],
        "superseded",
    )
    assert (second["state"], second["session_id"]) == ("published", new.session_id)
    assert second["dispatch_key"] != first["dispatch_key"]
    assert port.typed == [
        (PANE, f"HARNESS_PACKET_READY {first['packet_id']}\n"),
        (NEXT_PANE, f"HARNESS_PACKET_READY {second['packet_id']}\n"),
    ]


def test_a_transient_refusal_is_retried_and_the_wake_is_sent_once(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I1: the route refuses BEFORE any write, so a refusal is never
    terminal. Only a typed envelope is."""

    seat = reviewer_seat("alpha")
    bind_pane(flow, "alpha", seat)
    port = PanePort()
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    flow.daemon_tick()
    channel_delivers(flow)
    seat_stops(flow, monkeypatch, seat.session_id)
    (packet,) = flow.rows("seat_packets")

    port.alive = False
    tick(flow, port)
    tick(flow, port)  # refused again: still ONE recorded refusal
    assert port.typed == []
    ((kind, body),) = wake_events(flow)
    assert (kind, body["reason"]) == ("seat_packet.wake_not_sent", "signal_refused")
    assert flow.rows("lead_intake_deliveries") == []
    assert seat_packets_listed(flow)[0]["wake"] == "seat not woken: signal_refused"

    port.alive = True
    tick(flow, port)
    assert port.typed == [(PANE, f"HARNESS_PACKET_READY {packet['packet_id']}\n")]

    tick(flow, port)
    assert len(port.typed) == 1
    assert [kind for kind, _body in wake_events(flow)] == [
        "seat_packet.wake_not_sent",
        "seat_packet.wake_sent",
    ]
    assert seat_packets_listed(flow)[0]["wake"] == "woken"


def _changed_columns(
    before: dict[str, Any], after: dict[str, Any]
) -> dict[str, list[set[str]]]:
    """Per pull-path table, the columns each row changed (row order is
    stable: every table is read ``ORDER BY rowid``)."""

    changed: dict[str, list[set[str]]] = {}
    for table in FLOW_TABLES:
        if table == "lead_intake_deliveries":  # the wake route's own ledger
            continue
        assert len(before[table]) == len(after[table]), table
        changed[table] = [
            {column for column in new if new[column] != old[column]}
            for old, new in zip(before[table], after[table], strict=True)
        ]
    return changed


def _fail(flow: ProductionShapedFlow, port: PanePort, failure: str | None) -> None:
    """Make a ready (published, proven idle) seat unsignalable."""

    if failure == "lost_binding":  # a real ``state = 'lost'`` binding
        bindings = CmuxSurfaceBindings(database=flow.database, events=flow.events)
        binding = bindings.active_lead(reviewer_seat("alpha").cell_id)
        assert binding is not None
        bindings.mark_lost(binding.binding_id, reason="surface gone")
        assert bindings.active_lead(reviewer_seat("alpha").cell_id) is None
    if failure == "dead_surface":
        port.alive = False
    if failure == "raising_port":
        port.send_error = CmuxError("cmux send failed")


#: ``(failure, reason, journaled)``. ``journaled`` is how many events
#: the wake step appends across its two ticks. INFRA-419 correction
#: 267a7c2e P1: the wake now hands ``send`` a stable ``claim_id``, so a
#: route that actually REACHES the delivery boundary appends the route's
#: own ``lead_intake.nudge_claimed`` beside the wake's one outcome --
#: that claim event, written before the pane write, is what makes a
#: transient fault recoverable instead of terminal. A route that refuses
#: BEFORE any write (no binding, dead surface) still appends nothing but
#: the outcome.
FAILURES = [
    ("lost_binding", "no_surface_binding", 1),
    ("dead_surface", "signal_refused", 1),
    ("raising_port", "cmux_error", 2),
]


def _dispatch_wake_fetch(
    root: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> tuple[ProductionShapedFlow, PanePort, dict[str, Any]]:
    harness = ProductionShapedFlow(root, {"alpha": "claude"}, monkeypatch)
    assert harness.bind_reviewer("alpha").exit_code == 0
    port = PanePort()
    bind_pane(harness, "alpha", reviewer_seat("alpha"))
    harness.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    # The packet is dispatched by a daemon with NO wake step at all ...
    harness.daemon_tick()
    channel_delivers(harness)
    seat_stops(harness, monkeypatch, reviewer_seat("alpha").session_id)
    _fail(harness, port, failure)
    dispatched = harness.snapshot()
    # ... and then the wake step runs, twice. It never raises.
    tick(harness, port)
    tick(harness, port)
    after_wake = harness.snapshot()
    report: dict[str, Any] = {
        "wake_changed": _changed_columns(dispatched, after_wake),
        "wake_events": after_wake["events"] - dispatched["events"],
    }
    (fetched,) = seat_fetches(harness)
    report["fetch_exit"] = fetched["exit_code"]
    report["fetch_keys"] = sorted(fetched)
    after_fetch = harness.snapshot()
    report["fetch_changed"] = _changed_columns(after_wake, after_fetch)
    tick(harness, port)  # admission
    report["admit_changed"] = _changed_columns(after_fetch, harness.snapshot())
    report["wake_state"] = harness.rows("wake_deliveries")[0]["state"]
    return harness, port, report


@pytest.mark.parametrize(("failure", "reason", "journaled"), FAILURES)
def test_a_wake_that_cannot_be_sent_never_touches_the_pull_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    reason: str,
    journaled: int,
) -> None:
    woken_flow, woken_port, woken = _dispatch_wake_fetch(
        tmp_path / "woken", monkeypatch, None
    )
    harness, port, unwoken = _dispatch_wake_fetch(
        tmp_path / "unwoken", monkeypatch, failure
    )
    try:
        assert len(woken_port.typed) == 1
        assert port.typed == []
        # The wake step, sent or not, changed NO pull-path row at all and
        # journaled only the route's own claim (when it reached the
        # delivery boundary at all) plus ONE outcome, across two ticks.
        for report, expected in ((woken, 2), (unwoken, journaled)):
            assert not any(
                columns for rows in report["wake_changed"].values() for columns in rows
            )
            assert report["wake_events"] == expected
        # One recorded reason, no packet content.
        ((kind, body),) = wake_events(harness)
        assert (kind, body["reason"]) == ("seat_packet.wake_not_sent", reason)
        assert set(body) <= {
            "packet_id",
            "project_key",
            "seat_id",
            "session_id",
            "reason",
            "detail",
        }
        # ``packet-fetch`` and the admission behind it are identical,
        # column for column, whether or not the wake was sent.
        assert unwoken["fetch_exit"] == woken["fetch_exit"] == 0
        assert unwoken["fetch_keys"] == woken["fetch_keys"]
        assert unwoken["fetch_changed"] == woken["fetch_changed"]
        assert unwoken["admit_changed"] == woken["admit_changed"]
        assert unwoken["wake_state"] == woken["wake_state"] == "delivered"
    finally:
        harness.close()
        woken_flow.close()


@pytest.mark.parametrize(
    ("failure", "reason"), [(failure, reason) for failure, reason, _ in FAILURES]
)
def test_the_listing_names_an_unwoken_packet_and_its_clearing_action(
    flow: ProductionShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    reason: str,
) -> None:
    seat = reviewer_seat("alpha")
    port = PanePort()
    bind_pane(flow, "alpha", seat)
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    flow.daemon_tick()
    channel_delivers(flow)
    seat_stops(flow, monkeypatch, seat.session_id)

    # Ready, wake step not run yet: said so, truthfully.
    (pending,) = seat_packets_listed(flow)
    assert (pending["woken"], pending["wake"]) == (False, "wake pending")

    _fail(flow, port, failure)
    tick(flow, port)

    (shown,) = seat_packets_listed(flow)
    assert shown["woken"] is False
    assert shown["wake"] == f"seat not woken: {reason}"
    signal = (
        f"`hermes-orchestrator intake-signal --cell {seat.cell_id} "
        f"--session {seat.session_id} --packet {shown['packet_id']} --kind packet`"
    )
    fetch = (
        f"`hermes-orchestrator packet-fetch --session {seat.session_id} "
        f"--packet {shown['packet_id']}`"
    )
    # A bound seat names the agent-runnable signal; an unbound one only
    # the command the Reviewer session itself runs.
    assert (signal if failure != "lost_binding" else fetch) in shown["clearing"]
    assert (failure == "lost_binding") == ("intake-signal" not in shown["clearing"])
    assert "only relaunches a DEAD MANAGED seat" in shown["clearing"]
    human = invoke(
        [
            "--repo-root",
            str(flow.root),
            "--state-dir",
            str(flow.state_dir),
            "wake-deliver-administrative",
            "--project",
            "alpha",
            "--list-pending",
        ]
    ).stdout
    assert f"packet published, seat not woken: {reason}" in human
    # The pull path still works: the fetch succeeds and the row leaves.
    (fetched,) = seat_fetches(flow)
    assert fetched["exit_code"] == 0
    assert seat_packets_listed(flow) == []


def test_a_codex_routed_project_is_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard only: a Codex-routed project has no ``seat_packets`` rows, so
    the step has nothing to select (it would pass with a no-op tick)."""

    harness = ProductionShapedFlow(tmp_path, {"alpha": "codex"}, monkeypatch)
    try:
        harness.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
        harness.daemon_tick()
        before = harness.snapshot()
        port = PanePort()

        tick(harness, port)

        assert harness.snapshot() == before
        assert port.typed == []
        assert harness.rows("seat_packets") == []
        assert wake_events(harness) == []
        shown = json.loads(listing(harness, "alpha").stdout)["pending"]
        assert shown["seat_packets"] == []
    finally:
        harness.close()


def test_the_deliberate_signal_clears_a_waiting_packet_and_the_tick_stays_quiet(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I2: the listing's clearing action, run exactly as listed through
    ``cli.main``. The command is NOT under the tick's guard -- the
    invocation is the ownership assertion -- so it types inside the
    settle window the tick itself is still waiting out.

    Correction 267a7c2e P3: the state it is offered FOR is now part of
    the contract. Here the seat's channel took the push (startup is
    proven past) and the seat journaled its Stop; only the 90-second
    settle window has yet to elapse. The two states where the pane's
    prompt is unproven never name this command at all -- see
    ``test_the_clearing_action_for_an_unready_channel_never_types``."""

    seat = reviewer_seat("alpha")
    bind_pane(flow, "alpha", seat)
    port = PanePort()
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    flow.daemon_tick()
    channel_delivers(flow, seconds_ago=1)
    seat_stops(flow, monkeypatch, seat.session_id)
    tick(flow, port)
    assert port.typed == []
    (shown,) = seat_packets_listed(flow)
    assert shown["reason"] == "channel_push_settling"
    command = shown["clearing"].split("`")[1].split()
    assert command[:2] == ["hermes-orchestrator", "intake-signal"]
    (flow.root / "config" / "cmux.yaml").write_text(
        "cli:\n  - /usr/bin/false\n", encoding="utf-8"
    )
    monkeypatch.setattr("hermes_orchestrator.cli.CmuxCliAdapter", lambda *a, **k: port)

    result = invoke(
        [
            "--repo-root",
            str(flow.root),
            "--state-dir",
            str(flow.state_dir),
            *command[1:],
        ]
    )

    assert result.exit_code == 0, result.stdout + result.stderr
    assert port.typed == [(PANE, f"HARNESS_PACKET_READY {shown['packet_id']}\n")]
    assert seat_packets_listed(flow)[0]["wake"] == "woken"

    # Even once the settle window has elapsed, the automatic tick types
    # nothing more: the operator's own ``announced`` row is terminal.
    settled = (datetime.now(UTC) - timedelta(seconds=3600)).isoformat()
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE channel_events SET published_at = ?, updated_at = ? "
            "WHERE kind = 'HARNESS_PACKET_READY'",
            (settled, settled),
        )
    seat_stops(flow, monkeypatch, seat.session_id)
    tick(flow, port)
    tick(flow, port)
    assert len(port.typed) == 1
    assert wake_events(flow) == []


def test_the_daemon_command_ticks_the_runtimes_wake_step(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """M1: the REAL ``daemon --once`` command ticks whatever the runtime
    composed as ``seat_packet_wakes`` -- removing the daemon's
    ``seat_packet_wakes=runtime.seat_packet_wakes`` argument (``cli.py``)
    leaves no record and fails this test. (That the ACTIVE runtime
    composes one, with and without cmux, is asserted in
    ``tests/test_runtime.py``; this observe-mode fixture composes none,
    so the cmux-less step is attached to the real runtime here.)"""

    import hermes_orchestrator.cli as cli_module

    real_open_runtime = cli_module.open_runtime

    def open_runtime_with_the_cmuxless_step(*args: Any, **kwargs: Any) -> Any:
        runtime = real_open_runtime(*args, **kwargs)
        runtime.seat_packet_wakes = SeatPacketWakes(
            database=runtime.database, bindings=None, signal=None
        )
        return runtime

    monkeypatch.setattr(
        cli_module, "open_runtime", open_runtime_with_the_cmuxless_step
    )

    from hermes_orchestrator.agent_seat_port import SeatPacket, SeatRef
    from hermes_orchestrator.claude_seat_adapter import ClaudeCodeSeatAdapter
    from hermes_orchestrator.db import Database
    from hermes_orchestrator.events import EventStore

    repo_root, state_dir = configured_repo
    arguments = ["--repo-root", str(repo_root), "--state-dir", str(state_dir)]
    assert invoke([*arguments, "init"]).exit_code == 0
    session = "8cf9205d-db99-53b8-8f08-88df838725df"
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, cmux_surface_uuid, state, bound_at) "
                "VALUES ('worker-seat', 'reviewer-seat:demo', 1, ?, 'max-r', "
                "NULL, 'active', ?)",
                (session, datetime.now(UTC).isoformat()),
            )
        ref = SeatRef(
            runtime="claude-code",
            project_key="demo",
            role="merger",
            seat_id="reviewer-seat:demo",
            generation=1,
            session_id=session,
        )
        packet_id = ClaudeCodeSeatAdapter(database, EventStore(database)).deliver(
            ref,
            SeatPacket(
                packet_type="review",
                subject_ref=ref,
                body="hello",
                dispatch_key="a" * 40,
                subject="wake:demo:evt-1",
            ),
        )
    finally:
        database.close()

    assert invoke([*arguments, "daemon", "--once"]).exit_code == 0
    assert invoke([*arguments, "daemon", "--once"]).exit_code == 0

    database = Database.open(state_dir / "state.db")
    try:
        recorded = [
            (str(row["event_id"]), json.loads(row["payload_json"])["reason"])
            for row in database.execute(
                "SELECT event_id, payload_json FROM events "
                "WHERE event_type LIKE 'seat_packet.wake_%'"
            ).fetchall()
        ]
    finally:
        database.close()
    # Said once across two daemons, under the NON-terminal refusal id.
    assert recorded == [
        (f"seat-packet-wake-refused:{packet_id}", "cmux_not_configured")
    ]


def test_a_packet_already_signalled_through_the_route_is_never_typed_twice(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route writes its ``lead_intake_deliveries`` row BEFORE the pane
    write; a daemon that died before journaling the outcome (or an
    operator who signalled by hand) must not cause a second envelope."""

    seat = reviewer_seat("alpha")
    bind_pane(flow, "alpha", seat)
    port = PanePort()
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    flow.daemon_tick()
    channel_delivers(flow)
    seat_stops(flow, monkeypatch, seat.session_id)
    (packet,) = flow.rows("seat_packets")
    bindings = CmuxSurfaceBindings(database=flow.database, events=flow.events)
    asyncio.run(
        ManualIntakeSignal(database=flow.database, bindings=bindings, port=port).send(
            kind="HARNESS_PACKET_READY",
            packet_id=packet["packet_id"],
            cell_id=seat.cell_id,
            session_id=seat.session_id,
        )
    )
    assert len(port.typed) == 1

    tick(flow, port)
    tick(flow, port)

    assert len(port.typed) == 1
    assert wake_events(flow) == []
    assert seat_packets_listed(flow)[0]["wake"] == "woken"


def test_the_cmux_signal_grammar_admits_the_seat_packet_kind_and_nothing_wider() -> (
    None
):
    from hermes_orchestrator.cmux import INTAKE_SIGNAL_PATTERN

    packet_id = "0123456789abcdef0123456789abcdef"
    assert INTAKE_SIGNAL_PATTERN.fullmatch(f"HARNESS_PACKET_READY {packet_id}\n")
    for refused in (
        f"HARNESS_PACKET_READY {packet_id}",
        f"HARNESS_PACKET_READY {packet_id} extra\n",
        f"HARNESS_PACKET_READY {packet_id}\nrm -rf /\n",
        f"hermes-orchestrator packet-fetch --packet {packet_id}\n",
    ):
        assert INTAKE_SIGNAL_PATTERN.fullmatch(refused) is None, refused


def _ready_seat(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> tuple[Seat, dict[str, Any]]:
    """A bound managed seat with ONE published, pushed, settled packet and
    a journaled Stop -- the exact state the tick may type in."""

    seat = reviewer_seat("alpha")
    bind_pane(flow, "alpha", seat)
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    flow.daemon_tick()
    channel_delivers(flow)
    seat_stops(flow, monkeypatch, seat.session_id)
    (packet,) = flow.rows("seat_packets")
    return seat, packet


def _second_packet(flow: ProductionShapedFlow) -> None:
    """A CI-repair packet for the SAME seat, dispatched through the
    production adapter ``ClaudeMergerDelivery.deliver_ci_repair`` uses."""

    from hermes_orchestrator.agent_seat_port import SeatPacket, SeatRef
    from hermes_orchestrator.claude_seat_adapter import ClaudeCodeSeatAdapter

    (first,) = flow.rows("seat_packets")
    ref = SeatRef(
        runtime="claude-code",
        project_key=str(first["project_key"]),
        role=str(first["role"]),
        seat_id=str(first["seat_id"]),
        generation=int(first["seat_generation"]),
        session_id=str(first["session_id"]),
    )
    ClaudeCodeSeatAdapter(flow.database, flow.events).deliver(
        ref,
        SeatPacket(
            packet_type="ci_repair",
            subject_ref=ref,
            body="repair",
            dispatch_key="b" * 40,
            subject="ci:alpha:41",
        ),
    )


def test_one_transient_cmux_fault_is_retried_and_types_exactly_once(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 267a7c2e P1: ``deliver_intake_envelope`` raises once,
    after the route already reached its delivery boundary, and cmux is
    healthy again afterwards. The wake hands ``send`` a STABLE claim id,
    so the failed attempt leaves the unproven ``attempted`` row the
    route's own crash-safe path defines -- not ``announced`` -- the next
    tick replays the SAME claim, reads the pane back, finds no envelope,
    and types it. Exactly one envelope, and the listing never claims the
    seat was woken while nothing had been typed."""

    _seat, packet = _ready_seat(flow, monkeypatch)
    port = PanePort()
    port.send_error = CmuxError("transient cmux timeout")

    tick(flow, port)

    assert port.typed == []
    (row,) = flow.rows("lead_intake_deliveries")
    # The unproven state, with its send-lock released: nothing pretends
    # the envelope was announced.
    assert (row["state"], row["offer_token"]) == ("attempted", None)
    shown = seat_packets_listed(flow)[0]
    assert (shown["woken"], shown["wake"]) == (False, "seat not woken: cmux_error")

    port.send_error = None
    for _ in range(5):
        tick(flow, port)

    assert port.typed == [(PANE, f"HARNESS_PACKET_READY {packet['packet_id']}\n")]
    assert flow.rows("lead_intake_deliveries")[0]["state"] == "announced"
    assert seat_packets_listed(flow)[0]["wake"] == "woken"
    assert [kind for kind, _ in wake_events(flow)] == [
        "seat_packet.wake_not_sent",
        "seat_packet.wake_sent",
    ]


def test_an_envelope_already_on_the_pane_is_never_typed_a_second_time(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1, the other half of the crash-safe path: the envelope DID reach
    cmux and the daemon died before it could record that. The replay
    reads the pane back, finds its own claim's exact envelope, and
    settles the row from the pane instead of typing again."""

    seat, packet = _ready_seat(flow, monkeypatch)
    port = PanePort()
    envelope = f"HARNESS_PACKET_READY {packet['packet_id']}\n"

    # Exactly what a crash right after a successful pane write leaves:
    # the claim recorded, the row unproven, the envelope on the screen.
    port.typed.append((PANE, envelope))
    signal = ManualIntakeSignal(
        database=flow.database,
        bindings=CmuxSurfaceBindings(database=flow.database, events=flow.events),
        port=port,
    )
    from hermes_orchestrator.seat_packet_wakes import wake_claim_id

    port.send_error = CmuxError("the daemon died mid-send")
    with pytest.raises(CmuxError):
        asyncio.run(
            signal.send(
                kind="HARNESS_PACKET_READY",
                packet_id=str(packet["packet_id"]),
                cell_id=seat.cell_id,
                session_id=seat.session_id,
                claim_id=wake_claim_id(str(packet["packet_id"])),
            )
        )
    port.send_error = None
    assert flow.rows("lead_intake_deliveries")[0]["state"] == "attempted"

    for _ in range(3):
        tick(flow, port)

    assert port.typed == [(PANE, envelope)]  # the pane read-back, not a retype
    assert flow.rows("lead_intake_deliveries")[0]["state"] == "announced"
    assert seat_packets_listed(flow)[0]["wake"] == "woken"


def test_one_seat_is_typed_at_most_once_per_tick(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 267a7c2e P2: a review wake and a CI-repair packet on the
    SAME seat. One tick types ONE envelope -- the second would land in
    the turn the first just started -- and no later tick types the second
    until the seat's own Stop proves a new turn boundary."""

    seat, first = _ready_seat(flow, monkeypatch)
    _second_packet(flow)
    channel_delivers(flow)
    assert len(flow.rows("seat_packets", "WHERE state = 'published'")) == 2
    port = PanePort()

    tick(flow, port)

    assert len(port.typed) == 1
    assert port.typed[0][1] == f"HARNESS_PACKET_READY {first['packet_id']}\n"

    for _ in range(4):
        tick(flow, port)

    # The first wake is turn-start evidence for as long as its packet is
    # unfetched, so the second packet waits -- and says so.
    assert len(port.typed) == 1
    waiting = [p for p in seat_packets_listed(flow) if not p["woken"]]
    assert [p["reason"] for p in waiting] == ["seat_not_proven_idle"]

    # The seat fetches the first packet and reaches Stop: one new turn
    # boundary, one more typed envelope.
    assert flow.world.seat.packet_fetch(seat.session_id, str(first["packet_id"]))[
        "exit_code"
    ] == 0
    seat_stops(flow, monkeypatch, seat.session_id)
    tick(flow, port)

    assert len(port.typed) == 2


def test_two_stalled_packets_never_prove_each_other_busy(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2, the INFRA-245 shape: both packets were pushed AFTER the seat's
    last Stop, so each one's own published channel event is the only
    thing that looks like a newer turn start. Excluding the WHOLE
    per-session stalled set (what the hub's fallback already does) is
    what keeps them from suppressing each other into never being woken."""

    _seat, _first = _ready_seat(flow, monkeypatch)
    _second_packet(flow)
    channel_delivers(flow)
    pushed = (datetime.now(UTC) - timedelta(seconds=3600)).isoformat()
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE channel_events SET state = 'published', attempts = 1, "
            "published_at = ?, updated_at = ? WHERE kind = 'HARNESS_PACKET_READY'",
            (pushed, pushed),
        )
        connection.execute(
            "UPDATE events SET occurred_at = ? WHERE event_type = 'lead_turn.stopped'",
            ((datetime.now(UTC) - timedelta(seconds=7200)).isoformat(),),
        )
    port = PanePort()

    tick(flow, port)

    assert len(port.typed) == 1


def test_a_prompt_typed_into_the_seat_holds_the_wake_until_its_stop(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 (repro R7): the operator (or the Coordinator) types into the
    seat's pane AFTER its last Stop. The real ``UserPromptSubmit`` hook
    now records that turn start for a managed seat exactly as it does for
    a managed lead, the one idle predicate reads it, and the tick refuses
    to type into the middle of that turn until the seat's own Stop."""

    from hermes_orchestrator.native_intent import handle_hook_payload

    seat, _packet = _ready_seat(flow, monkeypatch)
    handle_hook_payload(
        flow.database,
        json.dumps(
            {
                "session_id": seat.session_id,
                "hook_event_name": "UserPromptSubmit",
                "prompt": "please re-run the failing test",
            }
        ).encode(),
        events=flow.events,
    )
    assert flow.rows(
        "events",
        "WHERE event_type = 'lead_prompt.submitted' "
        f"AND aggregate_id = '{seat.session_id}'",
    )
    port = PanePort()

    for _ in range(3):
        tick(flow, port)

    assert port.typed == []
    assert seat_packets_listed(flow)[0]["reason"] == "seat_not_proven_idle"

    seat_stops(flow, monkeypatch, seat.session_id)
    tick(flow, port)

    assert len(port.typed) == 1


def test_the_clearing_action_for_an_unready_channel_never_types(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 267a7c2e P3, closing the C1 Critical: for
    ``channel_not_connected`` the module's own docstring says a startup,
    trust or login dialog may be showing, and the deliberate
    ``intake-signal`` is unguarded BY DESIGN -- its trailing Enter would
    confirm that dialog. A named clearing action has to be safe in the
    state it is named for, so the listing offers the pull path there,
    and running exactly what it prints types nothing."""

    seat = reviewer_seat("alpha")
    bind_pane(flow, "alpha", seat)
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    flow.daemon_tick()
    port = PanePort()

    tick(flow, port)

    # The exact state: a bound pane, a packet, and a channel event the
    # seat's channel never took -- so nothing proves the startup dialog
    # is gone.
    assert port.typed == []
    assert [str(row["state"]) for row in flow.rows("channel_events")] == ["pending"]
    (shown,) = seat_packets_listed(flow)
    assert (shown["pane_bound"], shown["reason"]) == (True, "channel_not_connected")
    assert "intake-signal" not in shown["clearing"]
    command = shown["clearing"].split("`")[1].split()
    assert command[:2] == ["hermes-orchestrator", "packet-fetch"]

    (flow.root / "config" / "cmux.yaml").write_text(
        "cli:\n  - /usr/bin/false\n", encoding="utf-8"
    )
    monkeypatch.setattr("hermes_orchestrator.cli.CmuxCliAdapter", lambda *a, **k: port)
    result = invoke(
        [
            "--repo-root",
            str(flow.root),
            "--state-dir",
            str(flow.state_dir),
            *command[1:],
        ]
    )

    assert result.exit_code == 0, result.stdout + result.stderr
    assert port.typed == []


def test_the_clearing_action_for_a_busy_seat_never_types(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3, the other unsafe state: ``seat_not_proven_idle`` means the
    seat has no Stop newer than its last turn start, so the pane is
    mid-turn and the deliberate signal would interrupt it. The listing
    names the pull path and the wait, never the keystroke."""

    seat = reviewer_seat("alpha")
    bind_pane(flow, "alpha", seat)
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    flow.daemon_tick()
    channel_delivers(flow)  # pushed and settled; NO Stop was ever journaled
    port = PanePort()

    tick(flow, port)

    assert port.typed == []
    (shown,) = seat_packets_listed(flow)
    assert (shown["pane_bound"], shown["reason"]) == (True, "seat_not_proven_idle")
    assert "intake-signal" not in shown["clearing"]
    assert f"packet-fetch --session {seat.session_id}" in shown["clearing"]

    # And the signal IS offered again, unchanged, once the seat is ready.
    seat_stops(flow, monkeypatch, seat.session_id)
    ready = [p for p in seat_packets_listed(flow) if not p["woken"]]
    assert ready and ready[0]["reason"] is None


def test_a_siblings_fresh_push_holds_the_wake_until_it_too_has_settled(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction c04c2b90 P2 (Reviewer probe R12): STALLED carries the
    hub's age cutoff.

    Seat A's packet has been stalled for an hour and the seat's last Stop
    is half an hour old, so on its own it is ready to be typed. But the
    hub delivered sibling B's push 10 s ago -- inside the same settle
    window this step withholds a packet's OWN wake for -- and a turn may
    be starting on it right now. ``fallback_stalled_channel_events``
    would not call B stalled yet, so B stays in ``seat_is_idle``'s
    turn-start evidence and NOTHING is typed. Once B ages past the same
    bound it joins the stalled set, drops out of the idle proof, and A's
    envelope is typed exactly once."""

    _seat, first = _ready_seat(flow, monkeypatch)
    _second_packet(flow)
    stale = (datetime.now(UTC) - timedelta(seconds=3600)).isoformat()
    fresh = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE channel_events SET published_at = ?, updated_at = ? "
            "WHERE kind = 'HARNESS_PACKET_READY' AND packet_id = ?",
            (stale, stale, str(first["packet_id"])),
        )
        # B is exactly what the hub leaves behind on a push it just made.
        connection.execute(
            "UPDATE channel_events SET state = 'published', attempts = 1, "
            "published_at = ?, updated_at = ? "
            "WHERE kind = 'HARNESS_PACKET_READY' AND state = 'pending'",
            (fresh, fresh),
        )
        connection.execute(
            "UPDATE events SET occurred_at = ? WHERE event_type = 'lead_turn.stopped'",
            ((datetime.now(UTC) - timedelta(seconds=1800)).isoformat(),),
        )
    port = PanePort()

    tick(flow, port)

    assert port.typed == []
    shown = {row["packet_id"]: row["wake"] for row in seat_packets_listed(flow)}
    assert shown[str(first["packet_id"])] == "seat not woken: seat_not_proven_idle"
    assert shown["b" * 32] == "seat not woken: channel_push_settling"
    assert wake_events(flow) == []

    # The SAME push, now past the shared bound: it is stalled too.
    settled = (
        datetime.now(UTC)
        - timedelta(seconds=settle_seconds() + 10)
    ).isoformat()
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE channel_events SET published_at = ?, updated_at = ? "
            "WHERE kind = 'HARNESS_PACKET_READY' AND packet_id = ?",
            (settled, settled, "b" * 32),
        )

    tick(flow, port)

    assert [envelope.strip() for _ref, envelope in port.typed] == [
        f"HARNESS_PACKET_READY {first['packet_id']}"
    ]


def test_the_settle_bound_is_the_hubs_own_constant_and_not_a_copy() -> None:
    """Correction c04c2b90 P2: the cutoff is REUSED, never restated. The
    hub cannot be imported at this module's load time (``channel_hub``
    imports ``IntakeRefused``/``ManualIntakeSignal`` from ``lead_intake``,
    which ``seat_packet_wakes`` imports, and the ``--list-pending`` read
    must not drag the hub's sockets in), so it is resolved through the
    one accessor ``LeadIntakePoll._acquire`` already shares. This pins
    that the indirection still lands on the hub's own number."""

    from hermes_orchestrator.channel_hub import CHANNEL_EVENT_FALLBACK_SECONDS
    from hermes_orchestrator.lead_intake import channel_event_fallback_bound_seconds

    assert settle_seconds() == CHANNEL_EVENT_FALLBACK_SECONDS
    assert channel_event_fallback_bound_seconds() == CHANNEL_EVENT_FALLBACK_SECONDS


def test_a_fresh_reviewer_that_turned_before_its_first_packet_is_woken(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-579 (Coordinator evidence 26 Sep, packet 71872b8e): a fresh
    managed Reviewer seat -- a ``review``-lane lead binding, exactly what
    ``start-lane --lane review`` leaves -- answers a pane message BEFORE
    any packet is dispatched to it, then idles. That turn's prompt and
    Stop must be journaled for the seat, or the packet that arrives next
    can never be proven safe to type and sits ``published`` forever."""

    from hermes_orchestrator.native_intent import handle_hook_payload

    seat = reviewer_seat("alpha")
    no_project_cell(flow, seat)
    bindings = CmuxSurfaceBindings(database=flow.database, events=flow.events)
    binding = bindings.bind_lead(
        project_key="alpha",
        cell_id=seat.cell_id,
        session_id=seat.session_id,
        profile_alias=seat.profile_alias,
        ref=PANE,
        lane_role="review",
    )
    bindings.record_classic(binding.binding_id, seat.session_id)
    assert flow.rows("seat_packets") == []

    # The seat's first turn, with no packet anywhere: the real
    # UserPromptSubmit and Stop hooks.
    handle_hook_payload(
        flow.database,
        json.dumps(
            {
                "session_id": seat.session_id,
                "hook_event_name": "UserPromptSubmit",
                "prompt": "wait for a HARNESS_PACKET_READY wake",
            }
        ).encode(),
        events=flow.events,
    )
    seat_stops(flow, monkeypatch, seat.session_id)
    assert stops(flow, seat.session_id) == 1

    port = PanePort()
    flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    tick(flow, port)
    assert port.typed == []
    (packet,) = flow.rows("seat_packets")
    channel_delivers(flow)

    tick(flow, port)
    tick(flow, port)

    assert port.typed == [(PANE, f"HARNESS_PACKET_READY {packet['packet_id']}\n")]
    assert [(kind, body["packet_id"]) for kind, body in wake_events(flow)] == [
        ("seat_packet.wake_sent", packet["packet_id"])
    ]


def test_a_development_lane_binding_is_not_a_reviewer_seat(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The widened predicate is the ``review`` lane only: an active lead
    binding in any other lane with no ``project_cells`` row and no packet
    still journals nothing."""

    seat = reviewer_seat("alpha")
    bind_pane(flow, "alpha", seat)
    seat_stops(flow, monkeypatch, seat.session_id)
    assert stops(flow, seat.session_id) == 0
