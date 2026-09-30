"""INFRA-281 slice 3: a pending native input follows its seat on rotation.

A ``published`` ``lead_input.received`` control row is a human
correction to the lead SEAT's directive. Before this slice a rotation
swapped ``project_cells.session_id`` and left that row on the retired
session: the successor's continuation fence silently lifted and the
successor's own ``reconcile_input`` refused on session mismatch.

These tests drive the real writers end to end -- ``dispatch``, the real
``UserPromptSubmit`` recorder (``record_prompt_submitted``),
``prepare_takeover`` plus the staged-binding ``rotate``, ``work_context``
and the ``hermes-command`` ``reconcile_input`` handler -- reusing
``tests.test_takeover_continuation``'s visible-takeover fixture.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.execution_occupancy import active_workers
from hermes_orchestrator.hermes_tools import ReconcileInputCommand
from hermes_orchestrator.intent_revision import unreconciled_inputs
from hermes_orchestrator.lead_children import LeadChildTracker
from hermes_orchestrator.lead_intake import LeadIntakePoll
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.native_intent import record_prompt_submitted
from hermes_orchestrator.profiles import ProfilePool
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.residual_completion import observe_residuals
from hermes_orchestrator.stalls import ScheduledResets
from hermes_orchestrator.subagent_packets import SubagentPackets
from hermes_orchestrator.work_context import work_context
from tests import test_takeover_continuation as takeover
from tests.test_takeover_continuation import SESSION_ID, _prepare_visible_takeover

# The visible-takeover fixtures, shared rather than copied.
database = takeover.database
queue = takeover.queue
registry = takeover.registry
profiles = takeover.profiles

PREDECESSOR = str(SESSION_ID)
OPERATION_PROMPT = "Stop after the parser change; do not touch the CLI."


def _reconcile(database: Database, **fields: Any) -> dict[str, Any]:
    """The production ``hermes-command`` ``reconcile_input`` handler,
    wired exactly as ``tests.test_cli._reconcile_input_handler`` does."""

    from hermes_orchestrator.cli import _hermes_handlers

    events = EventStore(database)
    runtime = SimpleNamespace(
        database=database,
        queue=QueueService(database, events, {"demo"}),
        cells=None,
        resets=ScheduledResets(database, events),
        control_operations=None,
    )
    handlers = _hermes_handlers(
        SimpleNamespace(repo_root=Path(".")),
        runtime,  # type: ignore[arg-type]
        LeadCorrectionOutbox(
            database=database,
            events=events,
            project_for_issue=lambda issue_id: "demo",
        ),
        SubagentPackets(database, events=events),
    )
    command = ReconcileInputCommand(
        intent="reconcile_input",
        reference=None,
        note=None,
        **fields,
    )
    return handlers["reconcile_input"](command)


def _readdressed(database: Database, operation_id: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'control_operation.readdressed' AND aggregate_id = ?",
            (operation_id,),
        )
    )


async def _takeover_with_native_input(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> tuple[dict[str, object], str]:
    ctx = await _prepare_visible_takeover(database, queue, profiles, tmp_path)
    receipt = record_prompt_submitted(
        database, session_id=PREDECESSOR, prompt=OPERATION_PROMPT
    )
    assert receipt.kind == "human", receipt
    assert receipt.operation_id is not None
    assert unreconciled_inputs(database, PREDECESSOR) == (receipt.operation_id,)
    return ctx, receipt.operation_id


@pytest.mark.asyncio
async def test_rotation_carries_the_unreconciled_input_to_the_successor(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    ctx, operation_id = await _takeover_with_native_input(
        database, queue, profiles, tmp_path
    )
    successor = str(ctx["replacement_session"])

    rotated = await ctx["service"].rotate(  # type: ignore[attr-defined]
        "cell-demo",
        ctx["handoff_id"],
        staged_binding_id=ctx["staged"].binding_id,  # type: ignore[attr-defined]
    )
    assert str(rotated.session_id) == successor

    # The same operation id, now addressed to the successor; nothing left
    # on the retired predecessor.
    assert unreconciled_inputs(database, successor) == (operation_id,)
    assert unreconciled_inputs(database, PREDECESSOR) == ()
    assert _readdressed(database, operation_id) == 1
    event = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'control_operation.readdressed' AND aggregate_id = ?",
        (operation_id,),
    ).fetchone()
    assert json.loads(str(event["payload_json"])) == {
        "cell_id": "cell-demo",
        "kind": "lead_input.received",
        "from_session_id": PREDECESSOR,
        "session_id": successor,
    }

    context = work_context(
        database, successor, cell_id="cell-demo", slot_limits=lambda _p: 6
    )
    assert context is not None
    intent = context["intent"]
    assert [item["operation_id"] for item in intent["unreconciled_inputs"]] == [
        operation_id
    ]
    assert intent["continuation_fenced"] is True

    # The predecessor can no longer settle it; the successor can.
    with pytest.raises(ValueError, match="not an unreconciled native input"):
        _reconcile(
            database,
            operation_id=operation_id,
            session_id=PREDECESSOR,
            disposition="no_change",
        )
    result = _reconcile(
        database,
        operation_id=operation_id,
        session_id=successor,
        disposition="no_change",
    )
    assert result["unreconciled_inputs"] == []
    after = work_context(
        database, successor, cell_id="cell-demo", slot_limits=lambda _p: 6
    )
    assert after is not None
    assert after["intent"]["unreconciled_inputs"] == []
    assert after["intent"]["continuation_fenced"] is False


@pytest.mark.asyncio
async def test_carried_input_can_be_marked_stale_by_a_successor_prompt(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """The human-origin axis spans the sessions the row was carried
    from: the carried prompt's own event stays keyed to the predecessor,
    and a newer prompt typed into the successor makes it ``stale``."""

    ctx, operation_id = await _takeover_with_native_input(
        database, queue, profiles, tmp_path
    )
    successor = str(ctx["replacement_session"])
    await ctx["service"].rotate(  # type: ignore[attr-defined]
        "cell-demo",
        ctx["handoff_id"],
        staged_binding_id=ctx["staged"].binding_id,  # type: ignore[attr-defined]
    )

    # Nothing newer yet: 'stale' is refused (the carried input is found
    # on the predecessor's journal, not reported missing).
    with pytest.raises(ValueError, match="is the newest human input"):
        _reconcile(
            database,
            operation_id=operation_id,
            session_id=successor,
            disposition="stale",
        )

    newer = record_prompt_submitted(
        database, session_id=successor, prompt="Actually, finish the CLI too."
    )
    assert newer.kind == "human"
    result = _reconcile(
        database,
        operation_id=operation_id,
        session_id=successor,
        disposition="stale",
    )
    assert result["superseded_by_event_id"] == newer.event_id
    assert unreconciled_inputs(database, successor) == (newer.operation_id,)


@pytest.mark.asyncio
async def test_rotation_replay_and_successor_polls_readdress_exactly_once(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    ctx, operation_id = await _takeover_with_native_input(
        database, queue, profiles, tmp_path
    )
    successor = str(ctx["replacement_session"])
    service = ctx["service"]
    await service.rotate(  # type: ignore[attr-defined]
        "cell-demo",
        ctx["handoff_id"],
        staged_binding_id=ctx["staged"].binding_id,  # type: ignore[attr-defined]
    )
    snapshot = database.execute(
        "SELECT session_id, state, updated_at FROM control_operations "
        "WHERE operation_id = ?",
        (operation_id,),
    ).fetchone()

    # The already-transferred recovery pass, twice, then the successor's
    # own Stop-hook poll (which readdresses too): no second move.
    for _ in range(2):
        again = await service.rotate("cell-demo", ctx["handoff_id"])  # type: ignore[attr-defined]
        assert str(again.session_id) == successor
    LeadIntakePoll(database=database).next_offer(successor)

    assert _readdressed(database, operation_id) == 1
    assert tuple(
        database.execute(
            "SELECT session_id, state, updated_at FROM control_operations "
            "WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
    ) == tuple(snapshot)
    assert unreconciled_inputs(database, successor) == (operation_id,)


@pytest.mark.asyncio
async def test_reconcile_on_the_predecessor_before_transfer_wins_the_row(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """Competing mutation: the predecessor reconciles first. Exactly one
    writer wins the row -- it is settled on the predecessor and the
    transfer moves nothing."""

    ctx, operation_id = await _takeover_with_native_input(
        database, queue, profiles, tmp_path
    )
    successor = str(ctx["replacement_session"])
    _reconcile(
        database,
        operation_id=operation_id,
        session_id=PREDECESSOR,
        disposition="no_change",
    )
    await ctx["service"].rotate(  # type: ignore[attr-defined]
        "cell-demo",
        ctx["handoff_id"],
        staged_binding_id=ctx["staged"].binding_id,  # type: ignore[attr-defined]
    )
    assert _readdressed(database, operation_id) == 0
    row = database.execute(
        "SELECT session_id, state FROM control_operations WHERE operation_id = ?",
        (operation_id,),
    ).fetchone()
    assert (str(row["session_id"]), str(row["state"])) == (
        PREDECESSOR,
        "acknowledged",
    )
    assert unreconciled_inputs(database, successor) == ()
    with pytest.raises(ValueError, match="not an unreconciled native input"):
        _reconcile(
            database,
            operation_id=operation_id,
            session_id=successor,
            disposition="no_change",
        )


async def _rotate_with_predecessor_child_and_packet(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> tuple[str, str]:
    """Item 6 fixture: the predecessor reserves a packet for ENG-9 and its
    child starts under that exact invocation, with the launch-result
    binding recorded -- so before rotation the child is an evidenced
    ENG-9 residual and one Builder worker. Then the staged rotate.
    Returns ``(packet_id, child_id)``."""

    ctx = await _prepare_visible_takeover(database, queue, profiles, tmp_path)
    events = EventStore(database)
    packets = SubagentPackets(database, events=events)
    packet = packets.create(
        issue_id="ENG-9",
        project_key="demo",
        cell_id="cell-demo",
        session_id=PREDECESSOR,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/demo_parser.py",),
        worktree=str(tmp_path / "wt-eng-9"),
        red_test="tests/test_demo.py::test_red",
        verification=("uv run pytest tests/test_demo.py -q",),
        invariants="never touch the CLI",
        resource_note="single worker",
    )
    packets.reserve(
        packet.packet_id, session_id=PREDECESSOR, tool_use_id="toolu-pred-1"
    )
    tracker = LeadChildTracker(
        database, control=ControlOperations(database, events=events), events=events
    )
    assert tracker.child_started(
        PREDECESSOR, "agent-pred-1", spawn_tool_use_id="toolu-pred-1"
    )
    tracker.bind_invocations(
        PREDECESSOR, {"agent-pred-1": ("toolu-pred-1",)}, source="launch_result"
    )
    before = _residuals(database)
    assert ("packet", packet.packet_id) in before
    assert ("child", "agent-pred-1") in before
    assert active_workers(database, project_key="demo").count == 1

    await ctx["service"].rotate(  # type: ignore[attr-defined]
        "cell-demo",
        ctx["handoff_id"],
        staged_binding_id=ctx["staged"].binding_id,  # type: ignore[attr-defined]
    )
    return packet.packet_id, "agent-pred-1"


def _residuals(database: Database) -> set[tuple[str, str]]:
    inventory = observe_residuals(database, project_key="demo", issue_id="ENG-9")
    return {(r.kind, r.identity) for r in inventory.residuals}


@pytest.mark.asyncio
async def test_predecessor_packet_stays_a_residual_after_rotation(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    packet_id, _ = await _rotate_with_predecessor_child_and_packet(
        database, queue, profiles, tmp_path
    )
    assert ("packet", packet_id) in _residuals(database)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "INFRA-281 item 6 finding A, owned by INFRA-359: "
        "active_workers counts reserved "
        "subagent_packets by cell_id, so the retired predecessor's "
        "reservation occupies a Builder slot on the successor's cell"
    ),
)
@pytest.mark.asyncio
async def test_predecessor_reservation_is_not_a_successor_worker(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    await _rotate_with_predecessor_child_and_packet(database, queue, profiles, tmp_path)
    assert active_workers(database, project_key="demo").count == 0


@pytest.mark.asyncio
async def test_predecessor_started_child_stays_a_residual_after_rotation(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """The rotation moved the ENG-9 assignment to the successor; the
    predecessor's still-running child is found through the assignment's
    ``assignment.rebound`` history and keeps blocking completion."""

    _, child_id = await _rotate_with_predecessor_child_and_packet(
        database, queue, profiles, tmp_path
    )
    assignment_sessions = {
        str(row["session_id"])
        for row in database.execute(
            "SELECT session_id FROM lead_assignments WHERE issue_id = 'ENG-9'"
        ).fetchall()
    }
    assert PREDECESSOR not in assignment_sessions
    inventory = observe_residuals(database, project_key="demo", issue_id="ENG-9")
    child = [r for r in inventory.residuals if r.kind == "child"]
    assert [(r.identity, r.state, r.blocking) for r in child] == [
        (child_id, "started", True)
    ]


@pytest.mark.asyncio
async def test_predecessor_child_leaves_the_residuals_once_it_settles(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    _, child_id = await _rotate_with_predecessor_child_and_packet(
        database, queue, profiles, tmp_path
    )
    events = EventStore(database)
    tracker = LeadChildTracker(
        database, control=ControlOperations(database, events=events), events=events
    )
    assert ("child", child_id) in _residuals(database)
    tracker.child_completed(PREDECESSOR, child_id)
    state = database.scalar(
        "SELECT state FROM lead_children WHERE session_id = ? AND child_id = ?",
        (PREDECESSOR, child_id),
    )
    assert state == "completed"
    assert ("child", child_id) not in _residuals(database)
