"""Packet admission service tests (INFRA-186)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

import hermes_orchestrator.packet_admission as packet_admission_module
from hermes_orchestrator.coordinator_actions import (
    CoordinatorActionRequest,
    request_coordinator_action,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.decision_inbox import DecisionInbox
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.model_tiers import ModelTier, load_model_tiers
from hermes_orchestrator.operator_decisions import DecisionRefused, OperatorDecisions
from hermes_orchestrator.packet_admission import AdmissionDecision, PacketAdmission
from hermes_orchestrator.project_work_graph import issue_node_id
from hermes_orchestrator.residual_completion import observe_residuals
from hermes_orchestrator.subagent_packets import (
    MAX_ACTIVE_CHILDREN,
    SubagentPacket,
    SubagentPackets,
)
from tests.test_project_work_graph import text_worktree_identity

NOW = datetime(2026, 8, 30, 12, tzinfo=UTC)
SESSION = "11111111-2222-4333-8444-555555555555"
FOREIGN_SESSION = "66666666-7777-4888-9999-aaaaaaaaaaaa"
CELL_ID = "cell-demo"
PROJECT_KEY = "demo"
TOOL_USE_A = "tool-use-a"
TOOL_USE_B = "tool-use-b"

CONFIG_PATH = Path(__file__).parent.parent / "config" / "model-tiers.yaml"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def packets(database: Database) -> SubagentPackets:
    # INFRA-371 correction db630835: every packet ``create_packet`` plans
    # names a fake ``/work/...`` worktree that never exists, so the
    # write-boundary identity seam is the text-derived test double; the
    # tests about real alias convergence and the unprovable refusal
    # build their own store on the production default instead.
    return SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=text_worktree_identity,
    )


@pytest.fixture
def tiers() -> dict[str, ModelTier]:
    return load_model_tiers(CONFIG_PATH)


@pytest.fixture
def freeze_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "freeze"
    directory.mkdir()
    return directory


@pytest.fixture
def admission(
    database: Database,
    packets: SubagentPackets,
    tiers: dict[str, ModelTier],
    freeze_dir: Path,
) -> PacketAdmission:
    return PacketAdmission(
        database,
        packets=packets,
        tiers=tiers,
        freeze_dir=freeze_dir,
        now=lambda: NOW,
    )


def seed_active_cell(
    database: Database, *, session_id: str = SESSION, cell_id: str = CELL_ID
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, 'active', 'max-c', ?, ?, ?)",
            (cell_id, PROJECT_KEY, session_id, NOW.isoformat(), NOW.isoformat()),
        )


def seed_admitted_issue(
    database: Database,
    *,
    issue_id: str,
    project_key: str = PROJECT_KEY,
    state: str = "in_development",
) -> None:
    """INFRA-274: ``PacketAdmission`` now binds every admission to the
    packet's parent issue's work-graph execution identity, so a packet
    whose issue this helper never seeds is, by design, ``ISSUE_UNKNOWN``
    (see ``test_admit_refuses_scope_required_for_an_unknown_issue``)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, "
            "updated_at) VALUES (?, ?, 1, ?, ?, ?)",
            (issue_id, project_key, state, NOW.isoformat(), NOW.isoformat()),
        )


def create_packet(
    packets: SubagentPackets,
    *,
    database: Database,
    issue_id: str = "INFRA-186",
    session_id: str = SESSION,
    cell_id: str = CELL_ID,
    allowed_files: tuple[str, ...] = ("src/hermes_orchestrator/foo.py",),
    worktree: str = "/work/demo",
    model_tier: str = "sonnet",
    effort: str = "high",
    depends_on: tuple[str, ...] = (),
    issue_state: str | None = "in_development",
) -> SubagentPacket:
    """``issue_state`` seeds (or re-seeds) ``admitted_issues`` for
    ``issue_id`` so the packet's parent issue is an active work-graph
    execution identity by default -- pass ``None`` to leave the issue
    unadmitted (INFRA-274's ``scope_required: issue_unknown`` case)."""

    if issue_state is not None:
        seed_admitted_issue(
            database, issue_id=issue_id, project_key=PROJECT_KEY, state=issue_state
        )
    return packets.create(
        issue_id=issue_id,
        project_key=PROJECT_KEY,
        cell_id=cell_id,
        session_id=session_id,
        generation=1,
        model_tier=model_tier,
        effort=effort,
        allowed_files=allowed_files,
        worktree=worktree,
        depends_on=depends_on,
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )


def _prepared_event(packet_id: str) -> EventInput:
    """A write the ``prepare_brief`` hook makes on the reservation's own
    connection -- the stand-in for the real caller's contract-delivery
    journal entry, so the tests can prove it commits or rolls back with
    the reservation itself."""

    return EventInput(
        event_type="test.brief_prepared",
        aggregate_type="subagent_packet",
        aggregate_id=packet_id,
        payload={"packet_id": packet_id},
    )


def _prepared_events(database: Database) -> list[str]:
    return [
        str(row["aggregate_id"])
        for row in database.execute(
            "SELECT aggregate_id FROM events "
            "WHERE event_type = 'test.brief_prepared' ORDER BY sequence"
        ).fetchall()
    ]


def test_admit_refuses_unknown_packet(
    database: Database, admission: PacketAdmission
) -> None:
    seed_active_cell(database)

    decision = admission.admit(
        session_id=SESSION,
        packet_id="does-not-exist",
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_A,
    )

    assert decision == AdmissionDecision(
        allowed=False, reason="unknown packet", packet_id=None
    )


def test_admit_refuses_a_foreign_or_inactive_session(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    seed_active_cell(database, session_id=FOREIGN_SESSION, cell_id="cell-other")
    packet = create_packet(packets, database=database)

    decision = admission.admit(
        session_id=SESSION,
        packet_id=packet.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_A,
    )

    assert decision.allowed is False
    assert decision.reason == "no active cell owns this session"


def test_admit_refuses_wrong_model_tier(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    seed_active_cell(database)
    packet = create_packet(packets, database=database, model_tier="sonnet")

    decision = admission.admit(
        session_id=SESSION,
        packet_id=packet.packet_id,
        model="haiku",
        effort="high",
        tool_use_id=TOOL_USE_A,
    )

    assert decision.allowed is False
    assert decision.reason == "packet requires tier sonnet"


def test_admit_refuses_effort_outside_the_enum(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    seed_active_cell(database)
    packet = create_packet(
        packets, database=database, model_tier="sonnet", effort="high"
    )

    decision = admission.admit(
        session_id=SESSION,
        packet_id=packet.packet_id,
        model="sonnet",
        effort="extreme",
        tool_use_id=TOOL_USE_A,
    )

    assert decision.allowed is False
    assert decision.reason == "packet requires tier sonnet"


def test_admit_allows_overlapping_files_in_isolated_worktrees(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    seed_active_cell(database)
    reserved = create_packet(
        packets,
        database=database,
        issue_id="INFRA-186-a",
        allowed_files=("src/hermes_orchestrator/shared.py",),
        worktree="/work/a",
    )
    packets.reserve(reserved.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)
    candidate = create_packet(
        packets,
        database=database,
        issue_id="INFRA-186-b",
        allowed_files=("src/hermes_orchestrator/shared.py",),
        worktree="/work/b",
    )

    decision = admission.admit(
        session_id=SESSION,
        packet_id=candidate.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_B,
    )

    assert decision.allowed is True
    assert decision.reason == "reserved"


def test_admit_allows_disjoint_allowed_files(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    seed_active_cell(database)
    reserved = create_packet(
        packets,
        database=database,
        issue_id="INFRA-186-a",
        allowed_files=("src/hermes_orchestrator/shared.py",),
        worktree="/work/a",
    )
    packets.reserve(reserved.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)
    candidate = create_packet(
        packets,
        database=database,
        issue_id="INFRA-186-b",
        allowed_files=("src/hermes_orchestrator/other.py",),
        worktree="/work/b",
    )

    decision = admission.admit(
        session_id=SESSION,
        packet_id=candidate.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_B,
    )

    assert decision.allowed is True
    assert decision.packet_id == candidate.packet_id


def test_admit_refuses_the_same_worktree_as_a_reserved_packet(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    seed_active_cell(database)
    reserved = create_packet(
        packets,
        database=database,
        issue_id="INFRA-186-a",
        allowed_files=("src/hermes_orchestrator/a.py",),
        worktree="/work/shared",
    )
    packets.reserve(reserved.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)
    candidate = create_packet(
        packets,
        database=database,
        issue_id="INFRA-186-b",
        allowed_files=("src/hermes_orchestrator/b.py",),
        worktree="/work/shared",
    )

    decision = admission.admit(
        session_id=SESSION,
        packet_id=candidate.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_B,
    )

    assert decision.allowed is False
    assert decision.reason == (
        f"worktree conflict with running packet {reserved.packet_id[:8]}"
    )


def test_admit_refuses_under_resource_pressure(
    database: Database, packets: SubagentPackets, tiers: dict[str, ModelTier],
    freeze_dir: Path,
) -> None:
    seed_active_cell(database)
    packet = create_packet(packets, database=database)
    admission = PacketAdmission(
        database,
        packets=packets,
        tiers=tiers,
        freeze_dir=freeze_dir,
        headroom=lambda: False,
        now=lambda: NOW,
    )

    decision = admission.admit(
        session_id=SESSION,
        packet_id=packet.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_A,
    )

    assert decision.allowed is False
    assert decision.reason == "resource pressure refuses new subagents"


def test_admit_refuses_with_the_freeze_markers_reason(
    database: Database,
    packets: SubagentPackets,
    admission: PacketAdmission,
    freeze_dir: Path,
) -> None:
    seed_active_cell(database)
    packet = create_packet(packets, database=database)
    marker = freeze_dir / f"{SESSION}.frozen"
    marker.write_text("rotation in progress", encoding="utf-8")

    decision = admission.admit(
        session_id=SESSION,
        packet_id=packet.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_A,
    )

    assert decision.allowed is False
    assert decision.reason == "rotation in progress"


def test_admit_refuses_incomplete_dependencies_via_the_ledger(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    seed_active_cell(database)
    dependency = create_packet(packets, database=database, issue_id="INFRA-186-dep")
    dependent = create_packet(
        packets,
        database=database,
        issue_id="INFRA-186",
        depends_on=(dependency.packet_id,),
    )

    decision = admission.admit(
        session_id=SESSION,
        packet_id=dependent.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_A,
    )

    assert decision.allowed is False
    assert "not accepted" in decision.reason


def test_admit_refusal_is_backed_by_the_same_edge_derived_graph_parked_reason(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    """INFRA-280: the ledger's own explicit dependency check
    (``"not accepted"`` above) and the work graph ``_guard`` composes
    (:func:`~hermes_orchestrator.scheduler.graph_snapshot`) now read the
    SAME ``work_edges`` rows -- the graph independently reports the
    still-blocked dependent as not ``dispatch_eligible`` with a derived
    ``"waiting on packet:<id>"`` parked reason, never a persisted ready
    flag anywhere on the row."""

    from hermes_orchestrator import scheduler
    from hermes_orchestrator.project_work_graph import packet_node_id

    seed_active_cell(database)
    dependency = create_packet(packets, database=database, issue_id="INFRA-186-dep")
    dependent = create_packet(
        packets,
        database=database,
        issue_id="INFRA-186",
        depends_on=(dependency.packet_id,),
    )

    graph, _selection = scheduler.graph_snapshot(database, PROJECT_KEY, now=NOW,
        slot_limit=6,
    )
    node = next(
        candidate
        for candidate in graph.nodes
        if candidate.node_id == packet_node_id(dependent.packet_id)
    )
    assert node.dispatch_eligible is False
    assert node.parked_reason == f"waiting on {packet_node_id(dependency.packet_id)}"

    decision = admission.admit(
        session_id=SESSION,
        packet_id=dependent.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_A,
    )
    assert decision.allowed is False


def test_admit_reserves_the_packet_on_success(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    seed_active_cell(database)
    packet = create_packet(packets, database=database)

    decision = admission.admit(
        session_id=SESSION,
        packet_id=packet.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_A,
    )

    assert decision == AdmissionDecision(
        allowed=True,
        reason="reserved",
        packet_id=packet.packet_id,
        bound_node_id=issue_node_id("INFRA-186"),
    )
    reserved = packets.get(packet.packet_id)
    assert reserved.state == "reserved"
    row = database.execute(
        "SELECT tool_use_id FROM subagent_packets WHERE packet_id = ?",
        (packet.packet_id,),
    ).fetchone()
    assert str(row["tool_use_id"]) == TOOL_USE_A


def test_seventh_reservation_is_refused_while_six_are_active(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    """INFRA-215: the project contract permits at most six actively
    executing children for one project lead. A seventh valid,
    non-conflicting packet is refused at the launch boundary and stays
    ``planned`` -- never counted as started -- until capacity is
    released by a settlement, at which point it reserves cleanly."""

    seed_active_cell(database)
    six = [
        create_packet(
            packets,
            database=database,
            issue_id=f"INFRA-215-{index}",
            allowed_files=(f"src/hermes_orchestrator/six_{index}.py",),
            worktree=f"/work/six-{index}",
        )
        for index in range(MAX_ACTIVE_CHILDREN)
    ]
    for index, packet in enumerate(six):
        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=f"tool-six-{index}",
        )
        assert decision.allowed is True

    assert packets.active_children(CELL_ID) == MAX_ACTIVE_CHILDREN

    seventh = create_packet(
        packets,
        database=database,
        issue_id="INFRA-215-seventh",
        allowed_files=("src/hermes_orchestrator/seventh.py",),
        worktree="/work/seventh",
    )
    decision = admission.admit(
        session_id=SESSION,
        packet_id=seventh.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id="tool-seventh",
    )

    assert decision.allowed is False
    assert decision.reason == f"active child limit reached ({MAX_ACTIVE_CHILDREN})"
    assert packets.get(seventh.packet_id).state == "planned"
    assert packets.active_children(CELL_ID) == MAX_ACTIVE_CHILDREN

    # Settling one of the six releases exactly one slot of capacity.
    packets.settle(six[0].packet_id, outcome="completed", tool_use_id="tool-six-0")
    assert packets.active_children(CELL_ID) == MAX_ACTIVE_CHILDREN - 1

    decision = admission.admit(
        session_id=SESSION,
        packet_id=seventh.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id="tool-seventh",
    )
    assert decision.allowed is True
    assert packets.get(seventh.packet_id).state == "reserved"
    assert packets.active_children(CELL_ID) == MAX_ACTIVE_CHILDREN


def test_active_count_never_exceeds_six_during_three_issue_wave(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    """Acceptance evidence for INFRA-215's live scenario: three issues
    admitted into nine bounded implementation packets for one project
    lead. Every packet is eventually admitted, but the durable
    ``reserved`` count for the cell never exceeds six at any point
    during the wave -- proving truly executing children are
    distinguished from queued (``planned``) Agent calls."""

    seed_active_cell(database)
    all_ids = [
        create_packet(
            packets,
            database=database,
            issue_id=f"INFRA-215-issue-{issue}",
            allowed_files=(f"src/hermes_orchestrator/w{issue}_{slot}.py",),
            worktree=f"/work/issue-{issue}/{slot}",
        ).packet_id
        for issue in range(3)
        for slot in range(3)
    ]
    assert len(all_ids) == 9

    planned = list(all_ids)
    reserved: list[str] = []
    tool_use_of: dict[str, str] = {}
    settled: set[str] = set()
    max_active_at_once = 0
    counter = 0

    def admit_every_planned_packet() -> None:
        nonlocal counter, max_active_at_once
        for packet_id in list(planned):
            counter += 1
            tool_use_id = f"tool-{counter}"
            decision = admission.admit(
                session_id=SESSION,
                packet_id=packet_id,
                model="sonnet",
                effort="high",
                tool_use_id=tool_use_id,
            )
            max_active_at_once = max(
                max_active_at_once, packets.active_children(CELL_ID)
            )
            if decision.allowed:
                planned.remove(packet_id)
                reserved.append(packet_id)
                tool_use_of[packet_id] = tool_use_id

    # First pass over the whole wave: exactly six of the nine reserve;
    # the remaining three valid packets are refused and stay
    # planned/queued rather than being counted as started.
    admit_every_planned_packet()
    assert len(reserved) == MAX_ACTIVE_CHILDREN
    assert len(planned) == 9 - MAX_ACTIVE_CHILDREN
    assert packets.active_children(CELL_ID) == MAX_ACTIVE_CHILDREN

    # Drain the wave: settle whatever is reserved, freeing capacity,
    # and retry the queued packets, until every packet has executed.
    while planned or reserved:
        if reserved:
            packet_id = reserved.pop(0)
            packets.settle(
                packet_id, outcome="completed", tool_use_id=tool_use_of[packet_id]
            )
            settled.add(packet_id)
        admit_every_planned_packet()

    assert settled == set(all_ids)
    assert max_active_at_once == MAX_ACTIVE_CHILDREN


def test_admit_is_exactly_once_on_double_admission(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    seed_active_cell(database)
    packet = create_packet(packets, database=database)

    first = admission.admit(
        session_id=SESSION,
        packet_id=packet.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_A,
    )
    second = admission.admit(
        session_id=SESSION,
        packet_id=packet.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_B,
    )

    assert first.allowed is True
    assert second.allowed is False
    assert packets.get(packet.packet_id).state == "reserved"


def test_admit_is_exactly_once_on_a_repeated_admission_with_the_same_tool_use_id(
    database: Database, packets: SubagentPackets, admission: PacketAdmission
) -> None:
    """INFRA-338 item D(i): a caller that retries the SAME launch (the
    same ``tool_use_id`` as the reservation that already succeeded --
    e.g. a hook re-firing, or a retry after a response was lost) must
    never be told to launch a second child. The packet is already
    ``reserved`` and no longer ``planned``, so ``reserve``'s own CAS
    refuses the repeat exactly like any other already-reserved packet
    -- no duplicate ``subagent_packet.reserved`` event, no second
    launch."""

    seed_active_cell(database)
    packet = create_packet(packets, database=database)

    first = admission.admit(
        session_id=SESSION,
        packet_id=packet.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_A,
    )
    repeat = admission.admit(
        session_id=SESSION,
        packet_id=packet.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id=TOOL_USE_A,
    )

    assert first.allowed is True
    assert repeat.allowed is False
    assert packets.get(packet.packet_id).state == "reserved"
    rows = database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE event_type = 'subagent_packet.reserved' AND aggregate_id = ?",
        (packet.packet_id,),
    ).fetchone()
    assert rows["n"] == 1


def test_admit_closes_the_cells_dispatch_window_on_reservation(
    database: Database, packets: SubagentPackets, tiers: dict[str, ModelTier],
    freeze_dir: Path,
) -> None:
    """INFRA-253: a reservation is the useful dispatch that closes the
    cell's open capacity window, carrying the attribution the caller
    resolves for the project; a refusal counts a conflict instead."""

    from hermes_orchestrator.dispatch_metrics import DispatchMetrics

    seed_active_cell(database)
    metrics = DispatchMetrics(database, events=EventStore(database), now=lambda: NOW)
    metrics.open_window(
        project_key=PROJECT_KEY,
        cell_id=CELL_ID,
        session_id=SESSION,
        opened_by="child.completed",
        opened_ref="agent-1",
    )
    admission = PacketAdmission(
        database,
        packets=packets,
        tiers=tiers,
        freeze_dir=freeze_dir,
        now=lambda: NOW,
        metrics=metrics,
        attribution=lambda project_key: (f"rev-{project_key}", "exp/var"),
    )
    blocker = create_packet(
        packets, database=database, allowed_files=("src/hermes_orchestrator/foo.py",)
    )
    packets.reserve(blocker.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)
    overlapping = create_packet(
        packets,
        database=database,
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree="/work/demo",
    )

    refused = admission.admit(
        session_id=SESSION,
        packet_id=overlapping.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id="toolu_conflict",
    )
    assert refused.allowed is False
    window = metrics.open_for_cell(CELL_ID)
    assert window is not None and window.conflicts == 1

    disjoint = create_packet(
        packets,
        database=database,
        allowed_files=("src/hermes_orchestrator/bar.py",),
        worktree="/work/c",
    )
    allowed = admission.admit(
        session_id=SESSION,
        packet_id=disjoint.packet_id,
        model="sonnet",
        effort="high",
        tool_use_id="toolu_ok",
    )
    assert allowed.allowed is True
    assert metrics.open_for_cell(CELL_ID) is None
    closed = metrics.get(window.window_id)
    assert closed.closed_by == "packet.reserved"
    assert closed.closed_ref == disjoint.packet_id
    assert closed.software_revision == f"rev-{PROJECT_KEY}"
    assert closed.cohort == "exp/var"
    assert closed.runtime == "claude-code"
    assert closed.conflicts == 1


class TestScopeRequiredGate:
    """INFRA-274 acceptance item 7: before a subagent launch is
    admitted, its parent issue must be bound to an active work-graph
    execution identity -- a terminal parent, or an issue with no
    ``admitted_issues`` row at all, fails closed with a typed
    ``scope_required`` reason before any packet row is written."""

    def test_terminal_parent_issue_refuses_before_any_write(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        packet = create_packet(
            packets, database=database, issue_id="INFRA-274-done", issue_state="done"
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        assert decision.reason == "scope_required: issue_terminal"
        assert decision.packet_id is None
        assert decision.bound_node_id is None
        # No reservation was attempted -- the packet stays exactly as
        # ``packets.create`` left it.
        assert packets.get(packet.packet_id).state == "planned"

    def test_in_development_parent_issue_is_allowed_as_before(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        packet = create_packet(
            packets,
            database=database,
            issue_id="INFRA-274-active",
            issue_state="in_development",
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is True
        assert decision.packet_id == packet.packet_id
        assert decision.bound_node_id == issue_node_id("INFRA-274-active")
        assert packets.get(packet.packet_id).state == "reserved"

    def test_unknown_issue_refuses_with_issue_unknown(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        packet = create_packet(
            packets,
            database=database,
            issue_id="INFRA-274-unadmitted",
            issue_state=None,
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        assert decision.reason == "scope_required: issue_unknown"
        assert decision.packet_id is None
        assert packets.get(packet.packet_id).state == "planned"

    def test_a_stale_planned_packet_for_the_same_issue_never_blocks_admission(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        """Acceptance item 8: only the parent issue's own execution
        identity gates admission -- an unrelated, still-``planned``
        historical packet for the SAME issue is not itself examined by
        this check and never blocks a new packet's admission."""

        seed_active_cell(database)
        stale = create_packet(
            packets,
            database=database,
            issue_id="INFRA-274-active",
            allowed_files=("src/hermes_orchestrator/stale.py",),
            worktree="/work/stale",
        )
        assert packets.get(stale.packet_id).state == "planned"

        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-274-active",
            allowed_files=("src/hermes_orchestrator/fresh.py",),
            worktree="/work/fresh",
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is True
        assert decision.packet_id == candidate.packet_id
        # The stale sibling is genuinely untouched by this admission.
        assert packets.get(stale.packet_id).state == "planned"


class TestAtomicParentGuardAtReservation:
    """INFRA-274 correction packet 4: the parent execution-identity
    proof must be part of the SAME ``BEGIN IMMEDIATE``/CAS that
    reserves the packet, not a separate, earlier read that a
    concurrent parent completion can interleave with."""

    def test_parent_completion_interleaved_before_reservation_is_refused(
        self, database: Database, packets: SubagentPackets, tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        """Step 5's preliminary check passes (the parent is still
        active), but the parent completes -- via the same
        headroom/capacity callback ``admit`` already calls at step 7,
        immediately before ``reserve`` opens its transaction -- before
        the reservation CAS runs. The in-transaction guard must catch
        this: the launch is refused with the typed ``scope_required``
        reason and the packet is left completely untouched."""

        seed_active_cell(database)
        issue_id = "INFRA-274-interleaved"
        packet = create_packet(
            packets, database=database, issue_id=issue_id, issue_state="in_development"
        )

        def complete_parent_then_allow_headroom() -> bool:
            # Simulates a concurrent completion winning the race between
            # ``_admit``'s preliminary (step 5) read and ``reserve``'s
            # own transaction (step 8): by the time headroom is
            # consulted -- the last hook before ``reserve`` is called --
            # the parent has already gone terminal.
            seed_admitted_issue(
                database, issue_id=issue_id, project_key=PROJECT_KEY, state="done"
            )
            return True

        admission = PacketAdmission(
            database,
            packets=packets,
            tiers=tiers,
            freeze_dir=freeze_dir,
            headroom=complete_parent_then_allow_headroom,
            now=lambda: NOW,
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        assert decision.reason == "scope_required: issue_terminal"
        assert decision.packet_id is None
        assert decision.bound_node_id is None
        # The CAS never ran -- the packet is still exactly ``planned``,
        # with no reservation row and no ``tool_use_id`` recorded.
        reserved = packets.get(packet.packet_id)
        assert reserved.state == "planned"
        row = database.execute(
            "SELECT tool_use_id FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()
        assert row["tool_use_id"] is None

    def test_reservation_winning_the_race_leaves_a_blocking_residual(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        """The reverse ordering: the parent is still active when
        ``reserve`` commits, so the packet is durably ``reserved``.
        A subsequent completion attempt must not be able to silently
        skip past it -- ``observe_residuals`` (read-only) proves the
        reserved packet is reported as a blocking residual for the
        parent issue, exactly as the completion barrier requires."""

        seed_active_cell(database)
        issue_id = "INFRA-274-reserved-first"
        packet = create_packet(
            packets, database=database, issue_id=issue_id, issue_state="in_development"
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is True
        assert packets.get(packet.packet_id).state == "reserved"

        inventory = observe_residuals(
            database, project_key=PROJECT_KEY, issue_id=issue_id
        )
        matching = [
            residual
            for residual in inventory.residuals
            if residual.kind == "packet" and residual.identity == packet.packet_id
        ]
        assert len(matching) == 1
        assert matching[0].blocking is True
        assert matching[0].state == "reserved"
        assert inventory.is_clear is False


class TestConfiguredSlotLimit:
    """INFRA-359 (correction d1dc74cc, P1): ``PacketAdmission`` threads
    ONE resolved per-project worker-slot limit into both the graph
    proof and the reservation CAS -- previously ``_admit`` called
    ``SubagentPackets.reserve`` with no ``limit`` at all (silently
    resolving the plain six-slot contract bound) even when a
    ``slot_limit`` resolver reflecting a narrower configured cap was
    available to the caller."""

    def _seed_live_worker(
        self, database: Database, *, session_id: str = SESSION
    ) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_children(session_id, child_id, "
                "execution, state, started_at, completed_at, "
                "tool_use_id) VALUES (?, 'occupying-child', 1, "
                "'started', ?, NULL, 'occupying-tool-use')",
                (session_id, NOW.isoformat()),
            )

    def test_max_slices_one_with_one_active_worker_refuses_before_any_reserve_write(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        seed_active_cell(database)
        self._seed_live_worker(database)
        packet = create_packet(packets, database=database, issue_id="INFRA-359-cap")

        admission = PacketAdmission(
            database,
            packets=packets,
            tiers=tiers,
            freeze_dir=freeze_dir,
            now=lambda: NOW,
            slot_limit=lambda project_key: 1,
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        assert decision.reason == "active child limit reached (1)"
        assert packets.get(packet.packet_id).state == "planned"
        row = database.execute(
            "SELECT tool_use_id FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()
        assert row["tool_use_id"] is None

    def test_max_slices_one_with_no_cap_pressure_admits(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        """The SAME ``max_slices=1`` resolver, but the sole slot is
        free -- the narrower configured limit narrows, it does not
        block outright."""

        seed_active_cell(database)
        packet = create_packet(packets, database=database, issue_id="INFRA-359-free")

        admission = PacketAdmission(
            database,
            packets=packets,
            tiers=tiers,
            freeze_dir=freeze_dir,
            now=lambda: NOW,
            slot_limit=lambda project_key: 1,
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is True
        assert packets.get(packet.packet_id).state == "reserved"

    def test_cell_deactivated_between_precheck_and_reserve_refuses_with_zero_writes(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        """Competing mutation: the session's cell is active at every
        precheck ``_admit`` runs (step 1 and the headroom callback),
        but a concurrent writer deactivates it before ``reserve``'s own
        transaction re-proves the packet's exact ``(cell_id,
        session_id)`` identity -- the CAS refuses on the now-stale
        identity, with zero writes, rather than trusting the earlier
        snapshot."""

        seed_active_cell(database)
        packet = create_packet(
            packets, database=database, issue_id="INFRA-359-cell-replaced"
        )

        def deactivate_cell_then_allow_headroom() -> bool:
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE project_cells SET state = 'failed' "
                    "WHERE cell_id = ?",
                    (CELL_ID,),
                )
            return True

        admission = PacketAdmission(
            database,
            packets=packets,
            tiers=tiers,
            freeze_dir=freeze_dir,
            headroom=deactivate_cell_then_allow_headroom,
            now=lambda: NOW,
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        assert "cell is not active" in decision.reason
        assert packets.get(packet.packet_id).state == "planned"
        row = database.execute(
            "SELECT tool_use_id FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()
        assert row["tool_use_id"] is None


class TestCoordinatorActionPendingGuard:
    """INFRA-339 packet 1 (Sol correction 03f54358): a coordinator
    action is an EXACT durable dependency of the packet that raised
    it. ``_guard`` refuses -- with zero reservation -- every repeated
    or concurrent admit of that SAME packet while the matching
    ``coordinator_action`` decision (``requesting_role="builder"``,
    ``work_ref == packet_id``) is pending; a decision for a different
    packet, a different role, or a different project/issue never
    blocks it; only resolving the EXACT decision releases the EXACT
    packet, exactly once, and that release survives a restart (a
    freshly reopened ``Database`` over the same path)."""

    @staticmethod
    def _wire(
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> tuple[PacketAdmission, OperatorDecisions, EventStore, LeadTerminalWakes]:
        events = EventStore(database)
        decisions = OperatorDecisions(database, now=lambda: NOW)
        wakes = LeadTerminalWakes(database=database, events=events, now=lambda: NOW)
        admission = PacketAdmission(
            database,
            packets=packets,
            tiers=tiers,
            freeze_dir=freeze_dir,
            now=lambda: NOW,
            decisions=decisions,
            events=events,
            coordinator_actions=wakes,
        )
        return admission, decisions, events, wakes

    @staticmethod
    def _pending_request(**overrides: object) -> CoordinatorActionRequest:
        fields: dict[str, object] = {
            "project_key": PROJECT_KEY,
            "issue_id": "INFRA-186",
            "requesting_role": "builder",
            "cell_id": CELL_ID,
            "session_id": SESSION,
            "blocker_code": "graph_unavailable",
            "detail": "graph selection failed: boom",
            "work_ref": "placeholder",
            "suggested_next_action": "retry once resolved",
        }
        fields.update(overrides)
        return CoordinatorActionRequest(**fields)  # type: ignore[arg-type]

    def test_pending_action_for_this_exact_packet_refuses_with_zero_reservation(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        seed_active_cell(database)
        packet = create_packet(packets, database=database, issue_id="INFRA-186")
        admission, decisions, events, wakes = self._wire(
            database, packets, tiers, freeze_dir
        )
        created = request_coordinator_action(
            database,
            decisions=decisions,
            inbox_wakes=wakes,
            events=events,
            request=self._pending_request(
                issue_id="INFRA-186", work_ref=packet.packet_id
            ),
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        assert decision.reason == (
            f"coordinator_action_pending: decision {created.decision_id}"
        )
        assert packets.get(packet.packet_id).state == "planned"

    def test_pending_action_for_a_different_packet_does_not_block_this_one(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        seed_active_cell(database)
        target = create_packet(
            packets,
            database=database,
            issue_id="INFRA-186",
            allowed_files=("src/hermes_orchestrator/a.py",),
            worktree="/work/a",
        )
        other = create_packet(
            packets,
            database=database,
            issue_id="INFRA-186-other",
            allowed_files=("src/hermes_orchestrator/b.py",),
            worktree="/work/b",
        )
        admission, decisions, events, wakes = self._wire(
            database, packets, tiers, freeze_dir
        )
        request_coordinator_action(
            database,
            decisions=decisions,
            inbox_wakes=wakes,
            events=events,
            request=self._pending_request(
                issue_id="INFRA-186-other", work_ref=other.packet_id
            ),
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=target.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is True
        assert decision.packet_id == target.packet_id

    def test_pending_merger_role_action_does_not_block_builder_admission(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        seed_active_cell(database)
        packet = create_packet(packets, database=database, issue_id="INFRA-186")
        admission, decisions, events, wakes = self._wire(
            database, packets, tiers, freeze_dir
        )
        request_coordinator_action(
            database,
            decisions=decisions,
            inbox_wakes=wakes,
            events=events,
            request=self._pending_request(
                requesting_role="merger",
                issue_id="INFRA-186",
                blocker_code="manifest_invalid",
                work_ref=packet.packet_id,
            ),
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is True

    def test_resolving_an_unrelated_decision_does_not_release_this_packet(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        seed_active_cell(database)
        target = create_packet(
            packets,
            database=database,
            issue_id="INFRA-186",
            allowed_files=("src/hermes_orchestrator/a.py",),
            worktree="/work/a",
        )
        other = create_packet(
            packets,
            database=database,
            issue_id="INFRA-186-other",
            allowed_files=("src/hermes_orchestrator/b.py",),
            worktree="/work/b",
        )
        admission, decisions, events, wakes = self._wire(
            database, packets, tiers, freeze_dir
        )
        target_request = request_coordinator_action(
            database,
            decisions=decisions,
            inbox_wakes=wakes,
            events=events,
            request=self._pending_request(
                issue_id="INFRA-186", work_ref=target.packet_id
            ),
        )
        other_request = request_coordinator_action(
            database,
            decisions=decisions,
            inbox_wakes=wakes,
            events=events,
            request=self._pending_request(
                issue_id="INFRA-186-other", work_ref=other.packet_id
            ),
        )

        inbox = DecisionInbox(database, decisions=decisions, wakes=wakes, events=events)
        inbox.resolve(
            other_request.decision_id,
            status="approved",
            answer="retry the other packet",
            source_message="operator: unrelated resolve",
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=target.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        assert decision.reason == (
            f"coordinator_action_pending: decision {target_request.decision_id}"
        )

    def test_forced_failure_then_repeated_and_concurrent_admits_stay_refused(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The exact production reproduction Sol's evidence describes:
        force the graph build to raise (an ``"admission failed
        unexpectedly"`` actionable refusal), observe the packet id
        pending, restore the dependency, and prove every repeated AND
        concurrent admit for that SAME packet stays refused --
        ``coordinator_action_pending``, zero reservations, no second
        request filed -- until the exact decision resolves.

        INFRA-359 (correction 138928fb, P4/8.5): ``reservation_guard_in``
        now composes ``build_graph``/``select_dispatch`` directly
        rather than ``scheduler.graph_snapshot`` (which does not yet
        accept ``adopting_packet``) -- forcing ``build_graph`` itself
        to raise reproduces the identical "graph store unreachable"
        failure shape."""

        seed_active_cell(database)
        issue_id = "INFRA-339-guard"
        packet = create_packet(
            packets, database=database, issue_id=issue_id, issue_state="in_development"
        )
        admission, decisions, _events, _wakes = self._wire(
            database, packets, tiers, freeze_dir
        )

        def _raise(*args: object, **kwargs: object) -> object:
            raise RuntimeError("graph store unreachable")

        with monkeypatch.context() as patched:
            patched.setattr(packet_admission_module, "build_graph", _raise)
            forced = admission.admit(
                session_id=SESSION,
                packet_id=packet.packet_id,
                model="sonnet",
                effort="high",
                tool_use_id=TOOL_USE_A,
            )

        assert forced.allowed is False
        assert forced.reason == "admission failed unexpectedly"

        pending = [
            row
            for row in decisions.inbox()
            if row.category == "coordinator_action"
            and row.paused_scope == packet.packet_id
        ]
        assert len(pending) == 1
        assert pending[0].requesting_role == "builder"
        assert pending[0].issue_id == issue_id
        decision_id = pending[0].decision_id

        # graph_snapshot is restored (the monkeypatch context above
        # already exited) -- every repeated admit must now be refused
        # by the EXACT pending decision, never by the graph again.
        for tool_use_id in (TOOL_USE_A, TOOL_USE_B, "tool-use-c"):
            refused = admission.admit(
                session_id=SESSION,
                packet_id=packet.packet_id,
                model="sonnet",
                effort="high",
                tool_use_id=tool_use_id,
            )
            assert refused.allowed is False
            assert refused.reason == (
                f"coordinator_action_pending: decision {decision_id}"
            )

        # Concurrent admits: each thread opens its OWN Database
        # connection to the same file (a shared sqlite3.Connection is
        # not safe to drive from multiple threads at once), exactly
        # like the existing concurrent-request idiom in
        # test_coordinator_actions.py.
        db_path = tmp_path / "state.db"
        results: list[AdmissionDecision] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker(tool_use_id: str) -> None:
            thread_database = Database.open(db_path)
            try:
                thread_events = EventStore(thread_database)
                thread_decisions = OperatorDecisions(thread_database, now=lambda: NOW)
                thread_wakes = LeadTerminalWakes(
                    database=thread_database, events=thread_events, now=lambda: NOW
                )
                thread_packets = SubagentPackets(
                    thread_database, events=thread_events, now=lambda: NOW
                )
                thread_admission = PacketAdmission(
                    thread_database,
                    packets=thread_packets,
                    tiers=tiers,
                    freeze_dir=freeze_dir,
                    now=lambda: NOW,
                    decisions=thread_decisions,
                    events=thread_events,
                    coordinator_actions=thread_wakes,
                )
                outcome = thread_admission.admit(
                    session_id=SESSION,
                    packet_id=packet.packet_id,
                    model="sonnet",
                    effort="high",
                    tool_use_id=tool_use_id,
                )
                with lock:
                    results.append(outcome)
            except BaseException as error:
                with lock:
                    errors.append(error)
            finally:
                thread_database.close()

        threads = [
            threading.Thread(target=worker, args=(f"tool-use-concurrent-{i}",))
            for i in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert not errors, errors
        assert len(results) == 4
        assert all(result.allowed is False for result in results)
        assert all(
            result.reason == f"coordinator_action_pending: decision {decision_id}"
            for result in results
        )

        reserved_count = int(
            database.scalar(
                "SELECT COUNT(*) FROM subagent_packets WHERE state = 'reserved'"
            )
        )
        assert reserved_count == 0
        still_only_one_pending = [
            row for row in decisions.inbox() if row.category == "coordinator_action"
        ]
        assert len(still_only_one_pending) == 1

    def test_resolving_exact_decision_releases_packet_once_and_survives_restart(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        seed_active_cell(database)
        packet = create_packet(packets, database=database, issue_id="INFRA-186")
        admission, decisions, events, wakes = self._wire(
            database, packets, tiers, freeze_dir
        )
        created = request_coordinator_action(
            database,
            decisions=decisions,
            inbox_wakes=wakes,
            events=events,
            request=self._pending_request(
                issue_id="INFRA-186", work_ref=packet.packet_id
            ),
        )

        blocked = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert blocked.allowed is False

        inbox = DecisionInbox(database, decisions=decisions, wakes=wakes, events=events)
        inbox.resolve(
            created.decision_id,
            status="approved",
            answer="retry",
            source_message="operator: retried",
            next_action=f"retry packet {packet.packet_id} admission",
        )

        # A second resolve of the SAME decision is refused, exactly
        # like every other operator-decision CAS -- it must never
        # create a second continuation.
        with pytest.raises(DecisionRefused):
            inbox.resolve(
                created.decision_id,
                status="approved",
                answer="retry again",
                source_message="operator: retried again",
            )

        # Restart safety: reopen the Database from the same path with
        # entirely fresh objects between the resolve and the admit.
        database.close()
        reopened = Database.open(tmp_path / "state.db")
        try:
            reopened_events = EventStore(reopened)
            reopened_decisions = OperatorDecisions(reopened, now=lambda: NOW)
            reopened_wakes = LeadTerminalWakes(
                database=reopened, events=reopened_events, now=lambda: NOW
            )
            reopened_packets = SubagentPackets(
                reopened, events=reopened_events, now=lambda: NOW
            )
            reopened_admission = PacketAdmission(
                reopened,
                packets=reopened_packets,
                tiers=tiers,
                freeze_dir=freeze_dir,
                now=lambda: NOW,
                decisions=reopened_decisions,
                events=reopened_events,
                coordinator_actions=reopened_wakes,
            )

            released = reopened_admission.admit(
                session_id=SESSION,
                packet_id=packet.packet_id,
                model="sonnet",
                effort="high",
                tool_use_id=TOOL_USE_B,
            )
            assert released.allowed is True
            assert released.packet_id == packet.packet_id

            # The ordinary dedup path, not a second coordinator-action
            # continuation, handles a replayed admit after release.
            replay = reopened_admission.admit(
                session_id=SESSION,
                packet_id=packet.packet_id,
                model="sonnet",
                effort="high",
                tool_use_id="tool-use-c",
            )
            assert replay.allowed is False
            assert "coordinator_action_pending" not in replay.reason

            reserved_count = int(
                reopened.scalar(
                    "SELECT COUNT(*) FROM subagent_packets WHERE state = 'reserved'"
                )
            )
            assert reserved_count == 1
        finally:
            reopened.close()


class TestPrepareBriefHook:
    """INFRA-304 (Sol correction 6fd70b63): the optional ``prepare_brief``
    hook is composed into the reservation's own ``after`` callable, so
    whatever a caller must prepare for the child it is about to launch is
    prepared and journaled INSIDE the one transaction that moves the
    packet ``planned`` -> ``reserved`` -- or rolled back with it."""

    def _admission(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> tuple[PacketAdmission, object]:
        from hermes_orchestrator.dispatch_metrics import DispatchMetrics

        metrics = DispatchMetrics(
            database, events=EventStore(database), now=lambda: NOW
        )
        metrics.open_window(
            project_key=PROJECT_KEY,
            cell_id=CELL_ID,
            session_id=SESSION,
            opened_by="child.completed",
            opened_ref="agent-1",
        )
        return (
            PacketAdmission(
                database,
                packets=packets,
                tiers=tiers,
                freeze_dir=freeze_dir,
                now=lambda: NOW,
                metrics=metrics,
            ),
            metrics,
        )

    def test_a_prepared_brief_commits_with_the_reservation(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        seed_active_cell(database)
        admission, metrics = self._admission(database, packets, tiers, freeze_dir)
        packet = create_packet(packets, database=database)
        observed: list[tuple[str, object, bool]] = []

        def _prepare(connection: object) -> str:
            row = connection.execute(  # type: ignore[attr-defined]
                "SELECT state, tool_use_id FROM subagent_packets "
                "WHERE packet_id = ?",
                (packet.packet_id,),
            ).fetchone()
            window_open = (
                connection.execute(  # type: ignore[attr-defined]
                    "SELECT COUNT(*) AS open FROM dispatch_windows "
                    "WHERE cell_id = ? AND closed_at IS NULL",
                    (CELL_ID,),
                ).fetchone()["open"]
                > 0
            )
            observed.append((str(row["state"]), row["tool_use_id"], window_open))
            EventStore(database).append(
                connection,  # type: ignore[arg-type]
                _prepared_event(packet.packet_id),
            )
            return "prepared-brief"

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
            prepare_brief=_prepare,
        )

        assert decision.allowed is True
        # The hook ran on the reservation's own connection, after the CAS
        # and after the dispatch-window close.
        assert observed == [("reserved", TOOL_USE_A, False)]
        assert decision.prepared_brief == "prepared-brief"
        assert decision.brief_error is None
        assert packets.get(packet.packet_id).state == "reserved"
        assert _prepared_events(database) == [packet.packet_id]
        assert metrics.open_for_cell(CELL_ID) is None

    def test_a_failed_prepare_rolls_the_whole_reservation_back(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        seed_active_cell(database)
        admission, metrics = self._admission(database, packets, tiers, freeze_dir)
        packet = create_packet(packets, database=database)
        window = metrics.open_for_cell(CELL_ID)
        assert window is not None

        def _prepare(connection: object) -> str:
            EventStore(database).append(
                connection,  # type: ignore[arg-type]
                _prepared_event(packet.packet_id),
            )
            raise RuntimeError("contract unavailable")

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
            prepare_brief=_prepare,
        )

        assert decision.allowed is False
        assert decision.reason == (
            "brief_contract_undelivered: RuntimeError: contract unavailable"
        )
        assert isinstance(decision.brief_error, RuntimeError)
        assert decision.packet_id is None
        # Reservation, tool-use binding, reserved blobs, reserved event,
        # window close and the hook's own write all rolled back together.
        reserved = packets.get(packet.packet_id)
        assert reserved.state == "planned"
        assert reserved.reserved_blobs is None
        assert _prepared_events(database) == []
        assert (
            database.execute(
                "SELECT COUNT(*) AS total FROM events "
                "WHERE event_type = 'subagent_packet.reserved'"
            ).fetchone()["total"]
            == 0
        )
        still_open = metrics.open_for_cell(CELL_ID)
        assert still_open is not None
        assert still_open.window_id == window.window_id
        # Not counted as a dispatch conflict either: nothing about the
        # cell's capacity refused this launch.
        assert still_open.conflicts == 0

        # The corrected retry, with a NEW tool-use id, reserves exactly
        # once -- the recovery the refusal instructs is executable.
        retry = admission.admit(
            session_id=SESSION,
            packet_id=packet.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_B,
            prepare_brief=lambda connection: "prepared-brief",
        )
        assert retry.allowed is True
        assert retry.prepared_brief == "prepared-brief"
        assert packets.get(packet.packet_id).state == "reserved"
        # The durable reservation names ONLY the successful invocation.
        assert [
            json.loads(str(row["payload_json"]))["tool_use_id"]
            for row in database.execute(
                "SELECT payload_json FROM events "
                "WHERE event_type = 'subagent_packet.reserved' ORDER BY sequence"
            ).fetchall()
        ] == [TOOL_USE_B]
