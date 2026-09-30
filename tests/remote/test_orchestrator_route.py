"""INFRA-250: production-composed proof of the two-identity delivery route.

A durable operator instruction must land in, and be fetched/disposed by,
the CURRENT exact global Orchestrator session -- never the project's
development-lead session, even though the lead's cell/session is the
CONTEXT the control/wake rows are filed under. This test wires the
REAL production pieces the way ``cli.py`` composes them for the
``orchestrator-surface`` wake target:

* a real
  :class:`~hermes_orchestrator.orchestrator_workspace.OrchestratorWorkspaceLifecycle`
  over a fake cmux port
  (:class:`~tests.test_orchestrator_workspace.FakeWorkspacePort`),
  proving exactly one marked workspace with two panes, one proving the
  Hermes role;
* the real :class:`~hermes_orchestrator.wake_routes.OrchestratorSurfaceWakeTransport`
  over that lifecycle;
* the real :class:`~hermes_orchestrator.lead_wakes.LeadWakeDelivery`
  driving that transport with ``require_ack=True`` -- the exact
  ``HermesWakeTarget`` default ``cli.py`` reads for
  ``kind="orchestrator-surface"`` (see ``config.py``'s
  ``HermesWakeTarget.require_ack`` docstring) -- so delivery moves a
  wake to ``signaled``, never straight to ``delivered``, and only the
  Orchestrator's own ``ack_wake`` (``LeadTerminalWakes.mark_delivered``)
  reaches the terminal state.

No test in this module ever calls ``mark_delivered`` to fake the
Orchestrator's own acknowledgement except by calling the SAME public
API ``cli.py``'s ``ack_wake`` command handler calls.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_wakes import LeadTerminalWakes, LeadWakeDelivery
from hermes_orchestrator.orchestrator_workspace import OrchestratorWorkspaceLifecycle
from hermes_orchestrator.remote.orchestrator_instructions import (
    OrchestratorInstructions,
    OrchestratorUnavailable,
    resolve_orchestrator_consumer,
    resolve_project_context,
)
from hermes_orchestrator.wake_routes import OrchestratorSurfaceWakeTransport
from tests.test_orchestrator_workspace import FakeWorkspacePort

REPO_ROOT = Path("/repo/orchestrator")
STATE_DIR = Path("/state/orchestrator")
NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
#: The project's development-lead CONTEXT session -- filed as the
#: control/wake rows' own ``session_id`` column, but never authorized
#: as the Orchestrator for fetch/disposition.
CONTEXT_SESSION = "33333333-3333-4333-8333-333333333333"
INSTRUCTION_TEXT = "pause project demo and wait for operator confirmation"


@dataclass
class DeliveringCmux:
    """Structural stand-in for the full CmuxControlPort: delivery only
    (mirrors ``tests/test_wake_routes.py``'s own fake)."""

    calls: list[tuple[CmuxSurfaceRef, str]] = field(default_factory=list)
    raises: Exception | None = None

    async def deliver_intake_envelope(
        self, ref: CmuxSurfaceRef, envelope: str
    ) -> None:
        if self.raises is not None:
            raise self.raises
        self.calls.append((ref, envelope))


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def seed_context(database: Database, *, project_key: str = "demo") -> None:
    """A seeded ACTIVE development cell -- the project's lead CONTEXT."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, lane_role, "
            "state, profile_alias, session_id, created_at, updated_at) "
            "VALUES ('cell-demo', ?, 'development', 'active', 'max-a', "
            "?, ?, ?)",
            (project_key, CONTEXT_SESSION, NOW.isoformat(), NOW.isoformat()),
        )


@dataclass
class Rig:
    database: Database
    control: ControlOperations
    wakes: LeadTerminalWakes
    instructions: OrchestratorInstructions
    lifecycle: OrchestratorWorkspaceLifecycle
    port: FakeWorkspacePort
    cmux: DeliveringCmux
    delivery: LeadWakeDelivery


def build_rig(
    database: Database,
    *,
    port: FakeWorkspacePort | None = None,
    cmux: DeliveringCmux | None = None,
) -> Rig:
    events = EventStore(database)
    control = ControlOperations(database, events=events, now=lambda: NOW)
    wakes = LeadTerminalWakes(database=database, events=events, now=lambda: NOW)
    instructions = OrchestratorInstructions(
        database, events=events, control=control, wakes=wakes, now=lambda: NOW
    )
    live_port = port if port is not None else FakeWorkspacePort()
    bindings = CmuxSurfaceBindings(database=database, events=events)
    lifecycle = OrchestratorWorkspaceLifecycle(
        port=live_port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=live_port,
    )
    live_cmux = cmux if cmux is not None else DeliveringCmux()
    transport = OrchestratorSurfaceWakeTransport(lifecycle, live_cmux)
    # cli.py wiring (see cli.py's ``daemon`` command, ~line 8080): the
    # "orchestrator-surface" wake target is handed to
    # ``LeadWakeDelivery(runtime.lead_wakes, transport=wake_transport,
    # require_ack=wake_target.require_ack, ...)`` -- and
    # ``HermesWakeTarget.require_ack`` defaults to ``True`` for exactly
    # this kind (config.py), reproduced here rather than a shortcut
    # bare bool.
    delivery = LeadWakeDelivery(wakes, transport=transport, require_ack=True)
    return Rig(
        database=database,
        control=control,
        wakes=wakes,
        instructions=instructions,
        lifecycle=lifecycle,
        port=live_port,
        cmux=live_cmux,
        delivery=delivery,
    )


def signaled_consumer_ref(database: Database, wake_id: str) -> str:
    """The consumer ref the transport proved, recovered from the durable
    ``lead_wake.signaled`` event -- never re-derived or re-invoked."""

    row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'lead_wake.signaled' AND aggregate_id = ? "
        "ORDER BY rowid DESC LIMIT 1",
        (wake_id,),
    ).fetchone()
    assert row is not None, f"no lead_wake.signaled event for {wake_id!r}"
    payload = json.loads(str(row["payload_json"]))
    return str(payload["consumer_ref"])


@pytest.mark.asyncio
async def test_instruction_lands_in_exactly_the_proven_hermes_pane(
    database: Database,
) -> None:
    seed_context(database)
    rig = build_rig(database)
    state = await rig.lifecycle.ensure()
    assert state.outcome == "created"

    consumer = resolve_orchestrator_consumer(rig.lifecycle)
    context = resolve_project_context(database, "demo")
    assert context is not None

    receipt = rig.instructions.receive(
        instruction=INSTRUCTION_TEXT,
        instruction_sha256=hashlib.sha256(
            INSTRUCTION_TEXT.encode("utf-8")
        ).hexdigest(),
        photon_message_id="msg-1",
        consumer=consumer,
        context=context,
    )

    delivered_ids = await rig.delivery.drain()
    assert delivered_ids == (receipt.wake_id,)

    assert rig.cmux.calls == [
        (
            CmuxSurfaceRef(
                workspace_uuid=state.workspace_uuid,
                surface_uuid=state.lower.surface_uuid,
            ),
            f"HERMES_LEAD_WAKE {receipt.wake_id}\n",
        )
    ]

    status = rig.instructions.status(receipt.operation_id)
    assert status.delivered is False
    assert status.wake_state == "signaled"

    # (b) the Orchestrator's own ack_wake -- the SAME public API
    # cli.py's ack_wake command handler calls.
    consumer_ref = signaled_consumer_ref(database, receipt.wake_id)
    rig.wakes.mark_delivered(receipt.wake_id, consumer=consumer_ref)

    delivered_status = rig.instructions.status(receipt.operation_id)
    assert delivered_status.delivered is True
    assert delivered_status.wake_state == "delivered"


@pytest.mark.asyncio
async def test_fetch_authorizes_only_the_orchestrator_never_the_lead(
    database: Database,
) -> None:
    seed_context(database)
    rig = build_rig(database)
    await rig.lifecycle.ensure()
    consumer = resolve_orchestrator_consumer(rig.lifecycle)
    context = resolve_project_context(database, "demo")
    assert context is not None

    receipt = rig.instructions.receive(
        instruction=INSTRUCTION_TEXT,
        instruction_sha256=hashlib.sha256(
            INSTRUCTION_TEXT.encode("utf-8")
        ).hexdigest(),
        photon_message_id="msg-1",
        consumer=consumer,
        context=context,
    )
    await rig.delivery.drain()

    fetched = rig.instructions.fetch(
        receipt.operation_id, consumer_session=consumer.session_name
    )
    assert fetched["instruction"] == INSTRUCTION_TEXT
    assert fetched["project_key"] == "demo"

    with pytest.raises(PermissionError):
        rig.instructions.fetch(
            receipt.operation_id, consumer_session=context.session_id
        )


@pytest.mark.asyncio
async def test_record_disposition_authorizes_only_the_orchestrator(
    database: Database,
) -> None:
    seed_context(database)
    rig = build_rig(database)
    await rig.lifecycle.ensure()
    consumer = resolve_orchestrator_consumer(rig.lifecycle)
    context = resolve_project_context(database, "demo")
    assert context is not None

    receipt = rig.instructions.receive(
        instruction=INSTRUCTION_TEXT,
        instruction_sha256=hashlib.sha256(
            INSTRUCTION_TEXT.encode("utf-8")
        ).hexdigest(),
        photon_message_id="msg-1",
        consumer=consumer,
        context=context,
    )
    await rig.delivery.drain()

    # The project's own development lead is refused, and changes
    # nothing -- the operator correction's central rule.
    with pytest.raises(PermissionError):
        rig.instructions.record_disposition(
            receipt.operation_id,
            consumer_session=context.session_id,
            disposition="completed",
            note="from the lead -- must be refused",
        )
    control_row = database.execute(
        "SELECT state FROM control_operations WHERE operation_id = ?",
        (receipt.operation_id,),
    ).fetchone()
    assert control_row["state"] == "published"
    assert rig.instructions.status(receipt.operation_id).disposition is None

    status = rig.instructions.record_disposition(
        receipt.operation_id,
        consumer_session=consumer.session_name,
        disposition="completed",
        note="done",
    )
    assert status.disposition == "completed"
    control_row = database.execute(
        "SELECT state FROM control_operations WHERE operation_id = ?",
        (receipt.operation_id,),
    ).fetchone()
    assert control_row["state"] == "acknowledged"


@pytest.mark.asyncio
async def test_project_and_context_are_recorded_but_text_never_leaks(
    database: Database,
) -> None:
    seed_context(database)
    rig = build_rig(database)
    await rig.lifecycle.ensure()
    consumer = resolve_orchestrator_consumer(rig.lifecycle)
    context = resolve_project_context(database, "demo")
    assert context is not None

    receipt = rig.instructions.receive(
        instruction=INSTRUCTION_TEXT,
        instruction_sha256=hashlib.sha256(
            INSTRUCTION_TEXT.encode("utf-8")
        ).hexdigest(),
        photon_message_id="msg-1",
        consumer=consumer,
        context=context,
    )
    await rig.delivery.drain()
    rig.instructions.record_disposition(
        receipt.operation_id,
        consumer_session=consumer.session_name,
        disposition="completed",
        note="the secret disposition note",
    )

    wake_row = database.execute(
        "SELECT * FROM lead_terminal_wakes WHERE wake_id = ?",
        (receipt.wake_id,),
    ).fetchone()
    assert wake_row["project_key"] == "demo"
    assert wake_row["cell_id"] == context.cell_id
    assert INSTRUCTION_TEXT not in str(wake_row["reason"])

    control_row = database.execute(
        "SELECT * FROM control_operations WHERE operation_id = ?",
        (receipt.operation_id,),
    ).fetchone()
    assert control_row["project_key"] == "demo"
    assert control_row["cell_id"] == context.cell_id

    events = database.execute("SELECT payload_json FROM events").fetchall()
    assert events, "expected at least one journaled event"
    for row in events:
        payload = str(row["payload_json"])
        assert INSTRUCTION_TEXT not in payload
        assert "the secret disposition note" not in payload


def test_resolve_orchestrator_consumer_refuses_when_lifecycle_unavailable(
    database: Database,
) -> None:
    with pytest.raises(OrchestratorUnavailable):
        resolve_orchestrator_consumer(None)

    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM control_operations"
        ).fetchone()["n"]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM lead_terminal_wakes"
        ).fetchone()["n"]
        == 0
    )


@pytest.mark.asyncio
async def test_resolve_orchestrator_consumer_refuses_a_stale_session_name(
    database: Database,
) -> None:
    rig = build_rig(database)
    await rig.lifecycle.ensure()

    with pytest.raises(OrchestratorUnavailable):
        resolve_orchestrator_consumer(rig.lifecycle, session_name="stale-name")


@pytest.mark.asyncio
async def test_ambiguous_orchestrator_workspace_leaves_the_wake_pending(
    database: Database,
) -> None:
    seed_context(database)
    rig = build_rig(database)
    state = await rig.lifecycle.ensure()
    # A second, unrelated workspace happens to carry the same marker
    # token: which one is live is genuinely ambiguous, so the
    # transport must fail closed (mirrors
    # tests/test_wake_routes.py::test_two_candidate_workspaces_fail_closed).
    marker_title = rig.port.workspaces[state.workspace_uuid].title
    rig.port.seed_workspace(marker_title)

    consumer = resolve_orchestrator_consumer(rig.lifecycle)
    context = resolve_project_context(database, "demo")
    assert context is not None

    receipt = rig.instructions.receive(
        instruction=INSTRUCTION_TEXT,
        instruction_sha256=hashlib.sha256(
            INSTRUCTION_TEXT.encode("utf-8")
        ).hexdigest(),
        photon_message_id="msg-1",
        consumer=consumer,
        context=context,
    )

    delivered_ids = await rig.delivery.drain()

    assert delivered_ids == ()
    assert rig.cmux.calls == []
    wake = rig.wakes.get(receipt.wake_id)
    assert wake.state == "pending"
    status = rig.instructions.status(receipt.operation_id)
    assert status.delivered is False
    assert status.wake_state == "pending"


@pytest.mark.asyncio
async def test_duplicate_receive_types_the_envelope_exactly_once(
    database: Database,
) -> None:
    seed_context(database)
    rig = build_rig(database)
    await rig.lifecycle.ensure()
    consumer = resolve_orchestrator_consumer(rig.lifecycle)
    context = resolve_project_context(database, "demo")
    assert context is not None
    sha = hashlib.sha256(INSTRUCTION_TEXT.encode("utf-8")).hexdigest()

    first = rig.instructions.receive(
        instruction=INSTRUCTION_TEXT,
        instruction_sha256=sha,
        photon_message_id="msg-1",
        consumer=consumer,
        context=context,
    )
    await rig.delivery.drain()

    second = rig.instructions.receive(
        instruction=INSTRUCTION_TEXT,
        instruction_sha256=sha,
        photon_message_id="msg-1",
        consumer=consumer,
        context=context,
    )
    await rig.delivery.drain()

    assert second.duplicate is True
    assert second.operation_id == first.operation_id
    assert second.wake_id == first.wake_id
    assert len(rig.cmux.calls) == 1
