"""INFRA-313 end-to-end regression: a reviewer return, delivered through
the real ``LeadCorrectionOutbox`` entry point, becomes a graph-visible
rework packet (slice B/C); the daemon's slot-refill sweep (slice A)
directs the seat to it the moment a Builder slot is free and never
re-directs on replay; ``work_context`` (the service behind the
``work-context`` CLI command) reports it as the parent's own
continuation -- selected while eligible, one active worker and one less
of capacity once it is admitted and started, and parked "child slots
exhausted" for a second reviewer return once every slot is occupied.

Every step drives a real ``Database`` and the exact production entry
points named in the issue: ``LeadCorrectionOutbox.deliver`` (->
``deliver_in``), ``LeadTerminalWakes.commit_slot_refill`` via
``cli._run_daemon``'s maintenance tick, ``work_context``,
``PacketAdmission.admit`` and ``LeadChildTracker.child_started``. No
mocks -- every row is schema-shaped with distinct ids and real
Date-bearing fields, exactly as the slice A/B/C proofs already in this
suite build their scenes (``tests/test_lead_wakes.py``,
``tests/test_project_work_graph.py::TestReworkContinuation``,
``tests/test_work_context.py``, ``tests/test_packet_admission_graph.py
::TestReworkContinuationAdmission``).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator.cli import _run_daemon
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.execution_occupancy import active_workers
from hermes_orchestrator.lead_children import LeadChildTracker
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.model_tiers import load_model_tiers
from hermes_orchestrator.packet_admission import PacketAdmission
from hermes_orchestrator.subagent_packets import SubagentPackets
from hermes_orchestrator.work_context import work_context
from tests.test_cli import _slot_refill_wakes_in
from tests.test_project_work_graph import NOW, PROJECT, deliver_rework
from tests.test_supervisor import FakeService

SESSION = "22222222-3333-4444-8555-666666666666"
CELL_ID = "cell-1"
TOOL_USE_A = "tool-use-rework-a"

STOPPED_AT = NOW.isoformat()

CONFIG_PATH = Path(__file__).parent.parent / "config" / "model-tiers.yaml"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _seed_the_cell(database: Database, *, session_id: str = SESSION) -> None:
    """The one ACTIVE development cell this whole scene's seat binds to,
    seeded with a genuine UUID session id (``commit_slot_refill`` parses
    it as a :class:`uuid.UUID`) -- ``deliver_rework``'s own
    ``INSERT OR IGNORE`` for ``cell-1``/``demo`` then finds this row
    already there and leaves it untouched."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, lane_role, created_at, updated_at) "
            "VALUES (?, ?, 'active', 'max-a', ?, 'development', ?, ?)",
            (CELL_ID, PROJECT, session_id, NOW.isoformat(), NOW.isoformat()),
        )


def _insert_a_stop(database: Database, *, session_id: str = SESSION) -> None:
    """The one positive proof a turn ended: a ``lead_turn.stopped`` event
    with no later turn-starting evidence for this session -- the seat is
    then genuinely idle for ``commit_slot_refill`` (``seat_is_idle``)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO events(event_id, event_type, aggregate_type, "
            "aggregate_id, occurred_at, actor, payload_json) VALUES "
            "('evt-stop-313-e2e', 'lead_turn.stopped', 'lead_session', ?, "
            "?, 'lead', '{}')",
            (session_id, STOPPED_AT),
        )


@pytest.mark.asyncio
async def test_reviewer_return_refills_the_freed_slot_end_to_end(
    tmp_path: Path, database: Database
) -> None:
    """The full chain the issue asks for, one scene, real entry points
    throughout."""

    events = EventStore(database)

    # ---------------------------------------------------------------
    # (1) A reviewer return, through the real delivery path, for an
    # issue whose lease is the parent lane -- with a FREE child slot
    # (nothing else occupies the project's one Builder worker).
    # ---------------------------------------------------------------
    _seed_the_cell(database)
    lane_a = deliver_rework(database, tmp_path, issue_id="INFRA-313")
    _insert_a_stop(database)

    packet_id = "rework:corr-1"
    stored = SubagentPackets(database, events=events, now=lambda: NOW).get(packet_id)
    assert stored.state == "planned"
    assert stored.worktree == lane_a

    # ---------------------------------------------------------------
    # (2) The daemon maintenance tick / ``_sweep_slot_refill`` (slice A)
    # commits exactly ONE ``slot-refill:packet:<id>#1`` wake for
    # the seat, and a replayed tick commits nothing new.
    # ---------------------------------------------------------------
    wakes = LeadTerminalWakes(database=database, events=events, now=lambda: NOW)

    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        projects=(PROJECT,),
        wakes=wakes,
        slot_limits=lambda _project: 1,
    )
    rows = _slot_refill_wakes_in(tmp_path)
    assert len(rows) == 1
    assert rows[0]["turn_key"] == f"slot-refill:packet:{packet_id}#1"
    assert f"packet:{packet_id}" in rows[0]["reason"]
    assert "slot freed by daemon tick" in rows[0]["reason"]
    assert rows[0]["state"] == "pending"
    committed_wake_id = rows[0]["wake_id"]

    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        projects=(PROJECT,),
        wakes=wakes,
        slot_limits=lambda _project: 1,
    )
    replay_rows = _slot_refill_wakes_in(tmp_path)
    assert len(replay_rows) == 1
    assert replay_rows[0]["wake_id"] == committed_wake_id
    committed_events = database.execute(
        "SELECT COUNT(*) AS n FROM events WHERE event_type = 'lead_wake.committed'"
    ).fetchone()
    assert int(committed_events["n"]) == 1

    # ---------------------------------------------------------------
    # (3) ``work_context`` (the service behind ``work-context
    # --session``) lists the rework packet under ``dispatch.selected``
    # with the continuation verdict: eligible, selected, not parked.
    # ---------------------------------------------------------------
    context = work_context(database, SESSION, slot_limits=lambda _p: 1)
    assert context is not None
    [entry] = context["pending_corrections"]
    assert entry["correction_id"] == "corr-1"
    assert entry["issue_id"] == "INFRA-313"
    assert entry["rework_refusal"] is None
    assert entry["rework_packet"] == {
        "packet_id": packet_id,
        "state": "planned",
        "worktree": lane_a,
        "live": True,
        "graph_state": "ready",
        "parked_reason": None,
        "dispatch_eligible": True,
        "selected": True,
    }
    assert context["dispatch"] is not None
    assert f"packet:{packet_id}" in context["dispatch"]["selected"]
    assert context["wait_reason"] is None
    assert context["capacity"]["work_slices"] == {
        "cap": 1,
        "active": 0,
        "available": 1,
    }

    # ---------------------------------------------------------------
    # (4) ``PacketAdmission.admit`` + ``LeadChildTracker.child_started``
    # -- the packet is one active worker, capacity drops by one.
    # ---------------------------------------------------------------
    packets = SubagentPackets(database, events=events, now=lambda: NOW)
    admission = PacketAdmission(
        database,
        packets=packets,
        tiers=load_model_tiers(CONFIG_PATH),
        freeze_dir=tmp_path / "freeze",
        now=lambda: NOW,
        slot_limit=lambda _project: 1,
    )
    (tmp_path / "freeze").mkdir(exist_ok=True)

    decision = admission.admit(
        session_id=SESSION,
        packet_id=packet_id,
        model="sonnet",
        effort="medium",
        tool_use_id=TOOL_USE_A,
    )
    assert decision.allowed is True, decision.reason
    assert decision.reason == "reserved"
    assert active_workers(database, project_key=PROJECT).count == 1

    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=events, now=lambda: NOW),
        now=lambda: NOW,
    )
    assert tracker.child_started(
        SESSION, "rework-child", spawn_tool_use_id=TOOL_USE_A
    )

    context = work_context(database, SESSION, slot_limits=lambda _p: 1)
    assert context is not None
    assert context["capacity"]["work_slices"] == {
        "cap": 1,
        "active": 1,
        "available": 0,
    }

    # ---------------------------------------------------------------
    # (5) A second reviewer return, on a different issue's own lane,
    # while the project's one slot is occupied: it is visible (a
    # planned rework packet), reaches the continuation's capacity
    # branch (its own lane is free) and is parked "child slots
    # exhausted" -- so the tick commits no refill wake and
    # ``work_context`` reports the park instead of waiting silently.
    # ---------------------------------------------------------------
    lane_b = deliver_rework(
        database,
        tmp_path,
        issue_id="INFRA-313B",
        correction_id="corr-2",
        source="ci_failure",
        reviewed_sha="b" * 40,
    )
    assert lane_b != lane_a

    minted = wakes.commit_slot_refill(PROJECT, slot_limit=1, freed_by="daemon tick")
    assert minted == ()
    assert len(_slot_refill_wakes_in(tmp_path)) == 1

    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        projects=(PROJECT,),
        wakes=wakes,
        slot_limits=lambda _project: 1,
    )
    assert len(_slot_refill_wakes_in(tmp_path)) == 1

    context = work_context(database, SESSION, slot_limits=lambda _p: 1)
    assert context is not None
    corrections_by_id = {
        entry["correction_id"]: entry for entry in context["pending_corrections"]
    }
    assert set(corrections_by_id) == {"corr-1", "corr-2"}
    second = corrections_by_id["corr-2"]
    assert second["issue_id"] == "INFRA-313B"
    assert second["rework_packet"]["packet_id"] == "rework:corr-2"
    assert second["rework_packet"]["state"] == "planned"
    assert second["rework_packet"]["parked_reason"] == "child slots exhausted (1/1)"
    assert second["rework_packet"]["dispatch_eligible"] is False
    assert second["rework_packet"]["selected"] is False
    assert context["wait_reason"] == (
        "rework packet rework:corr-2 (correction corr-2) is parked: "
        "child slots exhausted (1/1)"
    )
    assert context["capacity"]["work_slices"] == {
        "cap": 1,
        "active": 1,
        "available": 0,
    }
