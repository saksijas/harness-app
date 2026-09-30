"""INFRA-338: a managed packet starts only when the SAME work graph
:mod:`~hermes_orchestrator.scheduler` uses for dispatch says its own
node is ``dispatch_eligible`` -- and two concurrent reservations can
never both acquire the same physical worktree. File scope may overlap.

Reuses the real, on-disk-schema fixtures and helpers from
``tests/test_packet_admission.py`` rather than re-inventing them or
mocking the guard: every assertion here runs the real
``PacketAdmission._guard`` inside the real ``SubagentPackets.reserve``
transaction, against the real ``project_work_graph.build_graph``.
"""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator import subagent_packets as subagent_packets_module
from hermes_orchestrator.db import Database
from hermes_orchestrator.dispatch_metrics import DispatchMetrics
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import (
    backfill_worktree_identities,
    bind_node,
    compute_git_worktree_identity,
)
from hermes_orchestrator.model_tiers import ModelTier, load_model_tiers
from hermes_orchestrator.packet_admission import PacketAdmission, reservation_guard_in
from hermes_orchestrator.project_pauses import ProjectPauses
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    build_graph,
    issue_node_id,
    packet_node_id,
)
from hermes_orchestrator.scheduler import select_dispatch
from hermes_orchestrator.subagent_packets import MAX_ACTIVE_CHILDREN, SubagentPackets
from hermes_orchestrator.system_winddown import request_wind_down
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.test_packet_admission import (
    CELL_ID,
    CONFIG_PATH,
    NOW,
    PROJECT_KEY,
    SESSION,
    TOOL_USE_A,
    TOOL_USE_B,
    create_packet,
    seed_active_cell,
    seed_admitted_issue,
)
from tests.test_project_work_graph import text_worktree_identity

# INFRA-338: fixtures are defined LOCALLY (mirroring
# ``tests/test_packet_admission.py``'s own fixtures exactly) rather
# than imported as fixture functions -- pytest resolves an imported
# fixture-function fine, but this repo's own convention (see e.g.
# ``tests/test_graph_claims_capacity.py``) only ever cross-imports
# plain helper functions and constants between test modules, never
# fixture callables, so ruff's redefinition check stays clean and this
# file only needs the one shared construction it actually reuses.


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture(autouse=True)
def _text_identity_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-371 correction 18656c91 (P0, the minted physical identity):
    every packet the pre-existing tests of this module plan names a
    fake, never-materialized worktree. Since the production
    write-boundary default (:func:`hermes_orchestrator.graph_lifecycle.
    compute_worktree_identity`) now REFUSES typed
    (``WorktreeIdentityUnprovable``) for a path that does not exist at
    all, those tests would now raise at planning time instead of
    getting the deterministic text-derived test double they assert on,
    so the module-level default (``SubagentPackets`` reads it at
    construction) is patched to the double here. The alias/unprovable
    tests below opt back into the real identity function explicitly,
    against real git checkouts."""

    monkeypatch.setattr(
        subagent_packets_module, "compute_worktree_identity", text_worktree_identity
    )


@pytest.fixture
def packets(database: Database) -> SubagentPackets:
    return SubagentPackets(database, events=EventStore(database), now=lambda: NOW)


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


def _node(graph, node_id: str):
    for node in graph.nodes:
        if node.node_id == node_id:
            return node
    raise AssertionError(f"{node_id!r} not found in graph nodes")


# ---------------------------------------------------------------------------
# 1. Graph agreement
# ---------------------------------------------------------------------------


class TestGraphAgreement:
    """For each way a packet can be blocked, ``build_graph`` and
    ``PacketAdmission.admit`` must agree that it is blocked -- though
    NOT always via the exact same refusal text: ``SubagentPackets
    .reserve`` already enforces dependency-acceptance and the active
    child cap itself, BEFORE the new graph-based guard ever runs (see
    ``test_reserve_guard_runs_after_dependency_and_measurement_checks
    _pass`` in ``tests/test_subagent_packets.py``), so those two cases
    are refused by that pre-existing, differently-worded check -- both
    still agree the packet is not dispatchable, and the shared
    dependency/capacity identity is present in both reasons. A file or
    worktree overlap has no such pre-existing reserve()-level check
    (that was the old, now-removed ``_overlap_conflict`` pre-check) and
    is instead ONLY caught by the guard's graph read -- for those, the
    reason strings are identical.
    """

    def test_a_unaccepted_dependency(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        dependency = create_packet(
            packets, database=database, issue_id="INFRA-338-a-dep"
        )
        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-a",
            depends_on=(dependency.packet_id,),
        )

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is False
        assert dependency.packet_id in (node.parked_reason or "")

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert decision.allowed is False
        assert dependency.packet_id in decision.reason

    def test_b_overlap_with_a_reserved_packet_on_a_file(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        blocker = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-b-blocker",
            allowed_files=("src/hermes_orchestrator/shared_b.py",),
            worktree="/work/b-blocker",
        )
        packets.reserve(blocker.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)
        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-b",
            allowed_files=("src/hermes_orchestrator/shared_b.py",),
            worktree="/work/b-candidate",
        )

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is True
        assert node.parked_reason is None

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_B,
        )
        assert decision.allowed is True
        assert decision.reason == "reserved"

    def test_c_overlap_on_the_same_worktree(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        blocker = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-c-blocker",
            allowed_files=("src/hermes_orchestrator/c_a.py",),
            worktree="/work/c-shared",
        )
        packets.reserve(blocker.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)
        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-c",
            allowed_files=("src/hermes_orchestrator/c_b.py",),
            worktree="/work/c-shared",
        )

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is False
        assert node.parked_reason is not None

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_B,
        )
        assert decision.allowed is False
        assert decision.reason == node.parked_reason

    def test_d_child_slots_exhausted(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        for index in range(MAX_ACTIVE_CHILDREN):
            filler = create_packet(
                packets,
                database=database,
                issue_id=f"INFRA-338-d-{index}",
                allowed_files=(f"src/hermes_orchestrator/d_{index}.py",),
                worktree=f"/work/d-{index}",
            )
            packets.reserve(
                filler.packet_id, session_id=SESSION, tool_use_id=f"tool-d-{index}"
            )
        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-d",
            allowed_files=("src/hermes_orchestrator/d_extra.py",),
            worktree="/work/d-extra",
        )

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is False
        assert str(MAX_ACTIVE_CHILDREN) in (node.parked_reason or "")

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id="tool-d-extra",
        )
        assert decision.allowed is False
        assert str(MAX_ACTIVE_CHILDREN) in decision.reason

    def test_e_terminal_parent_issue(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-e",
            issue_state="done",
        )

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is False
        assert "INFRA-338-e" in (node.parked_reason or "")
        assert "obsolete" in (node.parked_reason or "")

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        # The parent's execution identity (INFRA-274) is checked first,
        # ahead of the graph read, and independently proves the very
        # same fact the graph's "obsolete" marking records -- a
        # terminal parent issue -- so admission's own reason differs in
        # wording from the graph's, but never in substance.
        assert decision.allowed is False
        assert decision.reason == "scope_required: issue_terminal"

    def test_disjoint_packet_both_agree_admitted(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-disjoint",
            allowed_files=("src/hermes_orchestrator/disjoint.py",),
            worktree="/work/disjoint",
        )

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is True
        assert node.parked_reason is None

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert decision.allowed is True
        assert decision.packet_id == candidate.packet_id
        assert packets.get(candidate.packet_id).state == "reserved"


# ---------------------------------------------------------------------------
# 2. Two-connection concurrency
# ---------------------------------------------------------------------------


class TestTwoConnectionConcurrency:
    """Two independent OS-level ``Database.open`` handles (their own
    sqlite3 connection each, opened on the thread that uses it -- a
    connection cannot cross threads), racing two genuinely concurrent
    ``admit`` calls through a :class:`threading.Barrier`. SQLite's
    ``BEGIN IMMEDIATE`` write lock (``PRAGMA busy_timeout = 5000`` is
    already set by ``Database.open``) serializes the two transactions;
    the graph-eligibility guard proves only one CAN win when their
    scopes overlap."""

    def _run_two(self, db_path: Path, packet_ids: tuple[str, str]) -> list:
        tier_map = load_model_tiers(CONFIG_PATH)
        barrier = threading.Barrier(2)
        results: list[object] = [None, None]

        def worker(index: int, packet_id: str, tool_use_id: str) -> None:
            own_database = Database.open(db_path)
            try:
                own_packets = SubagentPackets(
                    own_database, events=EventStore(own_database), now=lambda: NOW
                )
                own_admission = PacketAdmission(
                    own_database,
                    packets=own_packets,
                    tiers=tier_map,
                    freeze_dir=db_path.parent / "freeze",
                    now=lambda: NOW,
                )
                barrier.wait(timeout=10)
                results[index] = own_admission.admit(
                    session_id=SESSION,
                    packet_id=packet_id,
                    model="sonnet",
                    effort="high",
                    tool_use_id=tool_use_id,
                )
            finally:
                own_database.close()

        threads = [
            threading.Thread(
                target=worker, args=(0, packet_ids[0], "tool-race-0")
            ),
            threading.Thread(
                target=worker, args=(1, packet_ids[1], "tool-race-1")
            ),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        return results

    @pytest.mark.parametrize("same_worktree", [True, False])
    def test_overlap_serializes_only_shared_worktrees(
        self, tmp_path: Path, same_worktree: bool
    ) -> None:
        db_path = tmp_path / "state.db"
        (db_path.parent / "freeze").mkdir(exist_ok=True)
        database = Database.open(db_path)
        try:
            seed_active_cell(database)
            packets = SubagentPackets(
                database, events=EventStore(database), now=lambda: NOW
            )
            first = create_packet(
                packets,
                database=database,
                issue_id="INFRA-338-race-a",
                allowed_files=("src/hermes_orchestrator/race.py",),
                worktree="/work/race-a",
            )
            second = create_packet(
                packets,
                database=database,
                issue_id="INFRA-338-race-b",
                allowed_files=("src/hermes_orchestrator/race.py",),
                worktree="/work/race-a" if same_worktree else "/work/race-b",
            )
        finally:
            database.close()

        results = self._run_two(db_path, (first.packet_id, second.packet_id))

        allowed = [r for r in results if r is not None and r.allowed]
        refused = [r for r in results if r is not None and not r.allowed]
        assert len(allowed) == (1 if same_worktree else 2)
        assert len(refused) == (1 if same_worktree else 0)

        verify_database = Database.open(db_path)
        try:
            rows = verify_database.execute(
                "SELECT packet_id, state FROM subagent_packets "
                "WHERE packet_id IN (?, ?)",
                (first.packet_id, second.packet_id),
            ).fetchall()
        finally:
            verify_database.close()
        states = {str(row["packet_id"]): str(row["state"]) for row in rows}
        reserved_count = sum(1 for state in states.values() if state == "reserved")
        planned_count = sum(1 for state in states.values() if state == "planned")
        assert reserved_count == (1 if same_worktree else 2)
        assert planned_count == (1 if same_worktree else 0)

    def test_disjoint_files_both_reserved(self, tmp_path: Path) -> None:
        db_path = tmp_path / "state.db"
        (db_path.parent / "freeze").mkdir(exist_ok=True)
        database = Database.open(db_path)
        try:
            seed_active_cell(database)
            packets = SubagentPackets(
                database, events=EventStore(database), now=lambda: NOW
            )
            first = create_packet(
                packets,
                database=database,
                issue_id="INFRA-338-race-c",
                allowed_files=("src/hermes_orchestrator/race_c.py",),
                worktree="/work/race-c",
            )
            second = create_packet(
                packets,
                database=database,
                issue_id="INFRA-338-race-d",
                allowed_files=("src/hermes_orchestrator/race_d.py",),
                worktree="/work/race-d",
            )
        finally:
            database.close()

        results = self._run_two(db_path, (first.packet_id, second.packet_id))

        assert results[0] is not None and results[0].allowed is True
        assert results[1] is not None and results[1].allowed is True

        verify_database = Database.open(db_path)
        try:
            rows = verify_database.execute(
                "SELECT state FROM subagent_packets WHERE packet_id IN (?, ?)",
                (first.packet_id, second.packet_id),
            ).fetchall()
        finally:
            verify_database.close()
        assert all(str(row["state"]) == "reserved" for row in rows)


# ---------------------------------------------------------------------------
# 3. Cross-executor claims
# ---------------------------------------------------------------------------


class TestCrossExecutorClaims:
    def test_other_issue_file_scope_allows_isolated_packet(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(
            database, issue_id="INFRA-338-other-owner", state="in_development"
        )
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_node(
            node_id="roadmap:other-owner",
            project_key=PROJECT_KEY,
            title="other owner",
            issue_id="INFRA-338-other-owner",
            claims=("file:src/hermes_orchestrator/cross.py",),
        )
        bind_node(
            database,
            node_id="roadmap:other-owner",
            execution_node=issue_node_id("INFRA-338-other-owner"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )

        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-cross-child",
            allowed_files=("src/hermes_orchestrator/cross.py",),
            worktree="/work/cross-child",
        )

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is True
        assert node.parked_reason is None

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert decision.allowed is True
        assert decision.reason == "reserved"

    def test_own_parent_issues_bound_roadmap_alias_never_blocks_its_own_child(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(
            database, issue_id="INFRA-338-parent", state="in_development"
        )
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_node(
            node_id="roadmap:parent-alias",
            project_key=PROJECT_KEY,
            title="parent alias",
            issue_id="INFRA-338-parent",
            claims=("file:src/hermes_orchestrator/own.py",),
        )
        bind_node(
            database,
            node_id="roadmap:parent-alias",
            execution_node=issue_node_id("INFRA-338-parent"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )

        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-parent",
            allowed_files=("src/hermes_orchestrator/own.py",),
            worktree="/work/own-child",
        )

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is True
        assert node.parked_reason is None

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert decision.allowed is True
        assert decision.packet_id == candidate.packet_id


# ---------------------------------------------------------------------------
# 3b. Returned packets keep their claims (Sol correction, INFRA-338 packet 1)
# ---------------------------------------------------------------------------


class TestReturnedPacketBlocksAdmission:
    """A packet holds its file/worktree claims while ``reserved`` AND
    ``returned`` -- ``PacketAdmission.admit`` refuses a second,
    overlapping packet's launch for exactly as long as the first one's
    claim is held, and the SAME reason the graph itself would give
    (``node.parked_reason``)."""

    def test_returned_packet_file_scope_allows_isolated_packet(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        first = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-returned-a",
            allowed_files=("src/hermes_orchestrator/held.py",),
            worktree="/work/returned-a",
        )
        packets.reserve(first.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)
        packets.settle(
            first.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
        )
        assert packets.get(first.packet_id).state == "returned"

        second = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-returned-b",
            allowed_files=("src/hermes_orchestrator/held.py",),
            worktree="/work/returned-b",
        )

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(second.packet_id))
        assert node.dispatch_eligible is True

        decision = admission.admit(
            session_id=SESSION,
            packet_id=second.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_B,
        )
        assert decision.allowed is True
        assert decision.reason == "reserved"

    def test_a_returned_packet_blocks_admission_of_an_overlapping_worktree(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        first = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-returned-wt-a",
            allowed_files=("src/hermes_orchestrator/a.py",),
            worktree="/work/shared-lane",
        )
        packets.reserve(first.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)
        packets.settle(
            first.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
        )
        assert packets.get(first.packet_id).state == "returned"

        second = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-returned-wt-b",
            allowed_files=("src/hermes_orchestrator/b.py",),
            worktree="/work/shared-lane",
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=second.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_B,
        )
        assert decision.allowed is False
        assert "worktree conflict" in decision.reason

    def test_accepting_the_returned_packet_releases_the_claim(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        first = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-accept-release",
            allowed_files=("src/hermes_orchestrator/release.py",),
            worktree="/work/accept-release",
        )
        packets.reserve(first.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)
        packets.settle(
            first.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
        )
        packets.accept(first.packet_id, evidence={"note": "reviewed"})
        assert packets.get(first.packet_id).state == "accepted"

        second = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-accept-release-b",
            allowed_files=("src/hermes_orchestrator/release.py",),
            worktree="/work/accept-release-b",
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=second.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_B,
        )
        assert decision.allowed is True

    def test_rejecting_the_returned_packet_releases_the_claim(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        first = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-reject-release",
            allowed_files=("src/hermes_orchestrator/release2.py",),
            worktree="/work/reject-release",
        )
        packets.reserve(first.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)
        packets.settle(
            first.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
        )
        packets.reject(first.packet_id, reason="scope drifted")
        assert packets.get(first.packet_id).state == "rejected"

        second = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-reject-release-b",
            allowed_files=("src/hermes_orchestrator/release2.py",),
            worktree="/work/reject-release-b",
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=second.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_B,
        )
        assert decision.allowed is True

    def test_a_failed_reservation_releases_the_claim(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        first = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-failed-release",
            allowed_files=("src/hermes_orchestrator/release3.py",),
            worktree="/work/failed-release",
        )
        packets.reserve(first.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)
        packets.settle(first.packet_id, outcome="failed", tool_use_id=TOOL_USE_A)
        assert packets.get(first.packet_id).state == "failed"

        second = create_packet(
            packets,
            database=database,
            issue_id="INFRA-338-failed-release-b",
            allowed_files=("src/hermes_orchestrator/release3.py",),
            worktree="/work/failed-release-b",
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=second.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_B,
        )
        assert decision.allowed is True


# ---------------------------------------------------------------------------
# 4. Pause / OFF
# ---------------------------------------------------------------------------


class TestPauseAndSystemHeld:
    def _snapshot(self, database: Database, packet_id: str) -> tuple[str, int]:
        state = str(
            database.execute(
                "SELECT state FROM subagent_packets WHERE packet_id = ?",
                (packet_id,),
            ).fetchone()["state"]
        )
        event_count = int(
            database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
        )
        return state, event_count

    def test_project_paused_refuses_with_zero_writes(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        candidate = create_packet(
            packets, database=database, issue_id="INFRA-338-paused"
        )
        ProjectPauses(database, events=EventStore(database), now=lambda: NOW).pause(
            PROJECT_KEY, reason="operator paused this project", actor="operator"
        )
        before = self._snapshot(database, candidate.packet_id)

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        assert decision.reason.startswith("project_paused:")
        assert "operator paused this project" in decision.reason
        after = self._snapshot(database, candidate.packet_id)
        assert after == before

        # INFRA-410: the admission gate above is unchanged -- it still
        # refuses on the ``project_pauses`` row BEFORE it ever builds a
        # graph, with the same typed reason and zero writes. What HAS
        # changed is that the graph no longer disagrees with it: a
        # pause IS a graph fact now, carried on the snapshot and
        # emptying dispatch eligibility, so a read surface can no
        # longer report this packet as dispatchable work that no
        # dispatcher would take (INFRA-379 finding F2).
        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        assert graph.pause is not None
        assert graph.pause.reason == "operator paused this project"
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is False
        assert node.parked_reason == graph.pause.describe()
        assert graph.eligible == ()

    def test_system_held_refuses_with_zero_writes(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        candidate = create_packet(
            packets, database=database, issue_id="INFRA-338-held"
        )
        request_wind_down(
            database,
            events=EventStore(database),
            actor="operator",
            reason="scheduled maintenance",
            now=lambda: NOW,
        )
        before = self._snapshot(database, candidate.packet_id)

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        assert decision.reason.startswith("system_held:")
        after = self._snapshot(database, candidate.packet_id)
        assert after == before


# ---------------------------------------------------------------------------
# 5. Window close commits with the reservation, plus D(ii) and D(iii)
# ---------------------------------------------------------------------------


class TestWindowCloseAtomicityAndCrashInjection:
    def _admission_with_metrics(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        *,
        metrics: DispatchMetrics,
    ) -> PacketAdmission:
        return PacketAdmission(
            database,
            packets=packets,
            tiers=tiers,
            freeze_dir=freeze_dir,
            now=lambda: NOW,
            metrics=metrics,
            attribution=lambda project_key: (f"rev-{project_key}", "exp/var"),
        )

    def test_window_closes_because_it_happens_inside_reserve(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        """There is no longer any code that runs AFTER
        ``self._packets.reserve(...)`` returns in ``_admit`` except
        building the ``AdmissionDecision`` -- closing the window now
        happens via ``reserve``'s own ``after`` parameter, on its
        reservation connection, before ``reserve`` returns. Proven by
        monkeypatching ``PacketAdmission._close_window_in`` (the only
        method that could have run the OLD post-return close) to a
        no-op that also asserts the packet is ALREADY reserved and the
        window is not yet closed when it fires -- i.e. it fires from
        inside ``reserve``, not after."""

        seed_active_cell(database)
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
        admission = self._admission_with_metrics(
            database, packets, tiers, freeze_dir, metrics=metrics
        )
        candidate = create_packet(
            packets, database=database, issue_id="INFRA-338-window"
        )

        seen_state_when_closing: list[str] = []
        real_close = PacketAdmission._close_window_in

        def spy(self, connection, *, cell_id, project_key, packet):
            row = connection.execute(
                "SELECT state FROM subagent_packets WHERE packet_id = ?",
                (packet.packet_id,),
            ).fetchone()
            seen_state_when_closing.append(str(row["state"]))
            return real_close(
                self,
                connection,
                cell_id=cell_id,
                project_key=project_key,
                packet=packet,
            )

        admission._close_window_in = spy.__get__(admission, PacketAdmission)

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is True
        # The packet was ALREADY "reserved" (the CAS had already run,
        # on this same connection) by the time the window closed.
        assert seen_state_when_closing == ["reserved"]
        assert metrics.open_for_cell(CELL_ID) is None

    def test_d_ii_a_crash_inside_attribution_defaults_and_still_closes_the_window(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        """Sol correction (INFRA-338 packet 3): only the OPTIONAL
        attribution lookup may fail silently -- it defaults to
        ``(None, None)`` rather than aborting the close, so the window
        still closes (with no attribution recorded) even though
        ``attribution`` crashed. This REPLACES the old (inverted)
        expectation that an attribution crash left the window open --
        that behavior came from suppressing the whole close, attribution
        included, as one unit; it no longer does."""

        seed_active_cell(database)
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

        def raising_attribution(project_key: str) -> tuple[str | None, str | None]:
            raise RuntimeError("simulated attribution crash")

        admission = PacketAdmission(
            database,
            packets=packets,
            tiers=tiers,
            freeze_dir=freeze_dir,
            now=lambda: NOW,
            metrics=metrics,
            attribution=raising_attribution,
        )
        candidate = create_packet(
            packets, database=database, issue_id="INFRA-338-crash-after"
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
        assert packets.get(candidate.packet_id).state == "reserved"
        # Attribution crashed and defaulted -- the window still closed.
        assert metrics.open_for_cell(CELL_ID) is None

    def test_d_ii_a_crash_inside_the_window_write_rolls_back_the_whole_reservation(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
    ) -> None:
        """Sol correction (INFRA-338 packet 3): unlike the OPTIONAL
        attribution lookup, a failure from the LOCAL window-close write
        (or its durable event) is NOT suppressed -- it propagates out
        of ``reserve``'s ``after`` callback and rolls back the WHOLE
        reservation transaction: the CAS, the
        ``subagent_packet.reserved`` event, and the window all revert
        together. ``admit`` still never raises."""

        seed_active_cell(database)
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

        def raising_close_window_in(self, connection, **kwargs):
            raise RuntimeError("simulated window-close write failure")

        metrics.close_window_in = raising_close_window_in.__get__(
            metrics, DispatchMetrics
        )

        admission = self._admission_with_metrics(
            database, packets, tiers, freeze_dir, metrics=metrics
        )
        candidate = create_packet(
            packets, database=database, issue_id="INFRA-338-window-write-crash"
        )
        before_events = int(
            database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
        )

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        assert decision.reason.startswith("reservation failed:")
        # The reservation rolled back: still planned, no reserved
        # event, and the window is still open.
        row = database.execute(
            "SELECT state, tool_use_id, reserved_blobs_json FROM subagent_packets "
            "WHERE packet_id = ?",
            (candidate.packet_id,),
        ).fetchone()
        assert str(row["state"]) == "planned"
        assert row["tool_use_id"] is None
        assert row["reserved_blobs_json"] is None
        reserved_events = int(
            database.execute(
                "SELECT COUNT(*) AS n FROM events "
                "WHERE event_type = 'subagent_packet.reserved' AND aggregate_id = ?",
                (candidate.packet_id,),
            ).fetchone()["n"]
        )
        assert reserved_events == 0
        after_events = int(
            database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
        )
        assert after_events == before_events
        assert metrics.open_for_cell(CELL_ID) is not None

    def test_d_iii_a_crash_inside_the_guard_leaves_zero_writes(
        self, database: Database, packets: SubagentPackets, admission: PacketAdmission
    ) -> None:
        seed_active_cell(database)
        candidate = create_packet(
            packets, database=database, issue_id="INFRA-338-crash-guard"
        )
        before_events = int(
            database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
        )

        def raising_guard(self, connection, **kwargs):
            raise RuntimeError("simulated crash inside guard")

        admission._guard = raising_guard.__get__(admission, PacketAdmission)

        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        assert decision.reason == "admission failed unexpectedly"
        row = database.execute(
            "SELECT state, tool_use_id, reserved_blobs_json FROM subagent_packets "
            "WHERE packet_id = ?",
            (candidate.packet_id,),
        ).fetchone()
        assert str(row["state"]) == "planned"
        assert row["tool_use_id"] is None
        assert row["reserved_blobs_json"] is None
        after_events = int(
            database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
        )
        assert after_events == before_events


# ---------------------------------------------------------------------------
# INFRA-371 (Fable correction 00c02a8b, packet 1, Critical): a same-issue
# parent/child pair sharing one PHYSICAL worktree is refused, not exempted
# -- through the real production entry path (``create_packet`` then
# ``PacketAdmission.admit``), and the identity comparison is canonical
# (a dot-segment or symlink alias of the identical real checkout collides
# exactly like an exact string match).
# ---------------------------------------------------------------------------


def seed_lease(
    database: Database, *, issue_id: str, path: Path, project_key: str = PROJECT_KEY
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'feature/x', 'origin', 'leased', ?, ?)",
            (
                f"lease-{issue_id}",
                project_key,
                issue_id,
                str(Path(path).parent),
                str(path),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _run_git(args: tuple[str, ...], cwd: Path) -> str:
    result = subprocess.run(
        ("git", *args), cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _real_repo(path: Path) -> Path:
    """A real git repository with one commit, so ``git worktree add`` works."""

    path.mkdir(parents=True, exist_ok=True)
    _run_git(("init", "-q"), path)
    _run_git(("config", "user.email", "sol@example.com"), path)
    _run_git(("config", "user.name", "Sol"), path)
    (path / "README.md").write_text("seed\n", encoding="utf-8")
    _run_git(("add", "-A"), path)
    _run_git(("commit", "-q", "-m", "seed"), path)
    return path


def _linked_worktree(repo: Path, path: Path, branch: str) -> Path:
    """A real ``git worktree add`` checkout of ``repo`` at ``path``."""

    _run_git(("worktree", "add", "-q", str(path), "-b", branch), repo)
    return path


def _production_stores(
    database: Database, tiers: dict[str, ModelTier], freeze_dir: Path
) -> tuple[SubagentPackets, PacketAdmission]:
    """The PRODUCTION write boundary: a packet store whose identity seam
    is the real ``compute_git_worktree_identity`` (two bounded ``git
    rev-parse`` calls in the checkout), and the real ``PacketAdmission``
    (the subagent-gate path) over it -- never the text double the
    module-level autouse seam installs for the fake-path tests."""

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )
    admission = PacketAdmission(
        database, packets=packets, tiers=tiers, freeze_dir=freeze_dir, now=lambda: NOW
    )
    return packets, admission


def _production_leases(database: Database) -> WorktreeLeases:
    return WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )


def _register_lease(
    leases: WorktreeLeases, *, issue_id: str, repo: Path, path: Path
) -> str:
    return leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT_KEY,
            issue_id=issue_id,
            repo_path=str(repo),
            path=str(path),
            branch=f"feature/{issue_id.lower()}",
            remote="origin",
        )
    ).lease_id


class TestSameIssueWorktreeIdentity:
    """INFRA-371 correction db630835 (required test 1, the admission /
    dispatch surface): ONE durable, typed worktree identity is
    established by the PRODUCTION write boundary (``SubagentPackets.
    create`` / ``WorktreeLeases.register``) while the checkout exists,
    and every later comparison -- ``build_graph``, ``select_dispatch``,
    ``PacketAdmission.admit`` (the subagent-gate path) -- consumes the
    stored identity, so unlinking a symlink alias, or removing the
    checkout itself, never changes the conflict verdict."""

    def _snapshot(self, database: Database, packet_id: str) -> tuple[dict, int, int]:
        packet_row = dict(
            database.execute(
                "SELECT * FROM subagent_packets WHERE packet_id = ?", (packet_id,)
            ).fetchone()
        )
        event_count = int(
            database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
        )
        window_count = int(
            database.execute(
                "SELECT COUNT(*) AS n FROM dispatch_windows"
            ).fetchone()["n"]
        )
        return packet_row, event_count, window_count

    def test_child_packet_naming_parents_live_lease_refuses(
        self,
        database: Database,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        seed_active_cell(database)
        repo = _real_repo(tmp_path / "repo")
        lane = _linked_worktree(repo, tmp_path / "lane", "feature/parent")
        leases = _production_leases(database)
        _register_lease(leases, issue_id="INFRA-371-parent", repo=repo, path=lane)
        packets, admission = _production_stores(database, tiers, freeze_dir)

        child = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-parent",
            allowed_files=("src/hermes_orchestrator/child.py",),
            worktree=str(lane),
        )
        # The write boundary stored the SAME typed identity for the
        # lease and the packet -- computed once each, from the live
        # checkout, never from the path text at comparison time.
        stored = database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
            (child.packet_id,),
        ).fetchone()["worktree_identity"]
        lease_identity = database.execute(
            "SELECT worktree_identity FROM worktree_leases WHERE issue_id = ?",
            ("INFRA-371-parent",),
        ).fetchone()["worktree_identity"]
        assert stored == lease_identity == compute_git_worktree_identity(str(lane))
        assert stored.startswith("wt:phys:")
        before = self._snapshot(database, child.packet_id)

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(child.packet_id))
        assert node.dispatch_eligible is False
        expected_reason = (
            f"worktree conflict with running node {issue_node_id('INFRA-371-parent')}"
        )
        assert node.parked_reason == expected_reason

        decision = admission.admit(
            session_id=SESSION,
            packet_id=child.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert decision.allowed is False
        assert decision.reason == expected_reason

        after = self._snapshot(database, child.packet_id)
        assert after == before

    def test_two_aliases_conflict_identically_through_alias_target_removal_and_reopen(
        self,
        database: Database,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Required test 1. Two symlink ALIASES of ONE real ``git worktree
        add`` checkout, each planned through the production
        ``SubagentPackets.create`` and driven through ``PacketAdmission``
        (the subagent-gate path) and ``build_graph``/``select_dispatch``:
        the first alias reserves; the second refuses with the identical
        typed conflict (a) while both aliases exist, (b) after the
        second alias is unlinked, (c) after the first alias is unlinked
        too, (d) after the TARGET checkout itself is removed, and (e)
        after ``Database.close``/``Database.open`` -- with no duplicate
        reservation, no dispatch window, no event on any refusal. Once
        the holder settles, the second admits exactly once."""

        seed_active_cell(database)
        repo = _real_repo(tmp_path / "repo")
        lane = _linked_worktree(repo, tmp_path / "lane", "feature/shared")
        alias_one = tmp_path / "alias-one"
        alias_two = tmp_path / "alias-two"
        alias_one.symlink_to(lane, target_is_directory=True)
        alias_two.symlink_to(lane, target_is_directory=True)
        packets, admission = _production_stores(database, tiers, freeze_dir)

        first = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-alias-a",
            allowed_files=("src/hermes_orchestrator/alias_a.py",),
            worktree=str(alias_one),
        )
        admitted = admission.admit(
            session_id=SESSION,
            packet_id=first.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id="tool-use-alias-1",
        )
        assert admitted.allowed is True
        second = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-alias-b",
            allowed_files=("src/hermes_orchestrator/alias_b.py",),
            worktree=str(alias_two),
        )
        identities = {
            str(row["packet_id"]): str(row["worktree_identity"])
            for row in database.execute(
                "SELECT packet_id, worktree_identity FROM subagent_packets"
            ).fetchall()
        }
        assert identities[first.packet_id] == identities[second.packet_id]
        assert identities[first.packet_id].startswith("wt:phys:")
        expected_reason = (
            f"worktree conflict with running packet {first.packet_id[:8]}"
        )

        def prove_identical(handle: Database, admit_with: PacketAdmission) -> None:
            before = self._snapshot(handle, second.packet_id)
            graph = build_graph(
                handle, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
            )
            node = _node(graph, packet_node_id(second.packet_id))
            assert node.dispatch_eligible is False
            assert node.parked_reason == expected_reason
            selection = select_dispatch(graph)
            assert packet_node_id(second.packet_id) not in selection.selected
            decision = admit_with.admit(
                session_id=SESSION,
                packet_id=second.packet_id,
                model="sonnet",
                effort="high",
                tool_use_id="tool-use-alias-2",
            )
            assert decision.allowed is False
            assert decision.reason == expected_reason
            assert self._snapshot(handle, second.packet_id) == before
            # Exactly one reservation exists, ever: the first alias's.
            reserved = [
                str(row["packet_id"])
                for row in handle.execute(
                    "SELECT packet_id FROM subagent_packets WHERE state = 'reserved'"
                ).fetchall()
            ]
            assert reserved == [first.packet_id]

        # (a) both aliases exist.
        prove_identical(database, admission)
        # (b) the second alias is gone; (c) the first alias is gone too.
        alias_two.unlink()
        prove_identical(database, admission)
        alias_one.unlink()
        prove_identical(database, admission)
        # (d) the TARGET checkout itself is removed -- nothing on disk
        # is left to recompute from; the stored identity decides alone.
        _run_git(("worktree", "remove", "--force", str(lane)), repo)
        assert not lane.exists()
        prove_identical(database, admission)
        # (e) a restart: the identity is a stored column, not a
        # function of the filesystem, so the verdict survives reopen.
        path = database.path
        database.close()
        reopened = Database.open(path)
        try:
            reopened_packets, reopened_admission = _production_stores(
                reopened, tiers, freeze_dir
            )
            prove_identical(reopened, reopened_admission)
            # Once the holder settles, the second admits exactly once.
            reopened_packets.reject(first.packet_id, reason="done with it")
            decision = reopened_admission.admit(
                session_id=SESSION,
                packet_id=second.packet_id,
                model="sonnet",
                effort="high",
                tool_use_id="tool-use-alias-2",
            )
            assert decision.allowed is True
            reserved = [
                str(row["packet_id"])
                for row in reopened.execute(
                    "SELECT packet_id FROM subagent_packets WHERE state = 'reserved'"
                ).fetchall()
            ]
            assert reserved == [second.packet_id]
        finally:
            reopened.close()

    def test_child_at_alias_of_parents_lease_alias_refuses_after_both_aliases_vanish(
        self,
        database: Database,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Packet vs PARENT: the parent's lease is registered through the
        production ``WorktreeLeases.register`` at one symlink alias of a
        real checkout, the child packet is planned at ANOTHER alias --
        the cross-executor conflict holds before and after both aliases
        are unlinked, and across reopen."""

        seed_active_cell(database)
        repo = _real_repo(tmp_path / "repo")
        parent_lane = _linked_worktree(repo, tmp_path / "parent-lane", "feature/p")
        lease_alias = tmp_path / "parent-lane-link"
        packet_alias = tmp_path / "parent-lane-link-2"
        lease_alias.symlink_to(parent_lane, target_is_directory=True)
        packet_alias.symlink_to(parent_lane, target_is_directory=True)
        _register_lease(
            _production_leases(database),
            issue_id="INFRA-371-alias-parent",
            repo=repo,
            path=lease_alias,
        )
        packets, admission = _production_stores(database, tiers, freeze_dir)
        child = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-alias-parent",
            allowed_files=("src/hermes_orchestrator/alias_c.py",),
            worktree=str(packet_alias),
        )
        expected_reason = (
            "worktree conflict with running node "
            f"{issue_node_id('INFRA-371-alias-parent')}"
        )

        def prove(handle: Database) -> None:
            graph = build_graph(
                handle, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
            )
            node = _node(graph, packet_node_id(child.packet_id))
            assert node.dispatch_eligible is False
            assert node.parked_reason == expected_reason

        prove(database)
        lease_alias.unlink()
        packet_alias.unlink()
        prove(database)
        decision = admission.admit(
            session_id=SESSION,
            packet_id=child.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert decision.allowed is False
        assert decision.reason == expected_reason

        database.close()
        reopened = Database.open(database.path)
        try:
            prove(reopened)
        finally:
            reopened.close()

    def test_lease_in_source_and_packet_in_cloned_checkout_do_not_conflict(
        self,
        database: Database,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Correction 97071647 (Sol packet 1, required test 3): a REAL
        ``git clone`` of a checkout that already holds a live lease is a
        genuinely DISTINCT physical checkout -- its own fresh
        ``wt:phys:`` identity, never the source's -- so a packet planned
        in the clone never conflicts with the source's lease through
        ``build_graph``, ``select_dispatch`` or ``PacketAdmission`` (the
        subagent-gate path), before or after a restart, and both admit
        concurrently with no duplicate rows or events on either side."""

        seed_active_cell(database)
        repo = _real_repo(tmp_path / "repo")
        leases = _production_leases(database)
        _register_lease(leases, issue_id="INFRA-371-source", repo=repo, path=repo)
        source_identity = database.execute(
            "SELECT worktree_identity FROM worktree_leases WHERE issue_id = ?",
            ("INFRA-371-source",),
        ).fetchone()["worktree_identity"]
        assert source_identity == compute_git_worktree_identity(str(repo))

        clone = tmp_path / "repo-clone"
        _run_git(("clone", "-q", str(repo), str(clone)), tmp_path)
        # A fresh clone never carries the source's gitdir marker (it is
        # a git-administrative file, never a tracked blob) -- confirmed
        # here rather than assumed.
        assert not (clone / ".git" / "hermes-worktree-identity").exists()

        packets, _admission = _production_stores(database, tiers, freeze_dir)
        packet = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-clone-child",
            allowed_files=("src/hermes_orchestrator/clone_child.py",),
            worktree=str(clone),
        )
        clone_identity = database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()["worktree_identity"]
        assert clone_identity != source_identity
        assert clone_identity == compute_git_worktree_identity(str(clone))
        assert clone_identity.startswith("wt:phys:")

        def prove_no_conflict(handle: Database) -> None:
            graph = build_graph(
                handle, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
            )
            node = _node(graph, packet_node_id(packet.packet_id))
            assert node.dispatch_eligible is True
            assert node.parked_reason is None
            selection = select_dispatch(graph)
            assert packet_node_id(packet.packet_id) in selection.selected

        prove_no_conflict(database)

        lease_rows_before = database.execute(
            "SELECT COUNT(*) AS n FROM worktree_leases"
        ).fetchone()["n"]
        packet_rows_before = database.execute(
            "SELECT COUNT(*) AS n FROM subagent_packets"
        ).fetchone()["n"]
        event_count_before = database.execute(
            "SELECT COUNT(*) AS n FROM events"
        ).fetchone()["n"]

        # Restart: the stored identities are columns, not recomputed
        # from the filesystem, so the no-conflict verdict survives
        # reopen with no duplicate rows or events on either side.
        path = database.path
        database.close()
        reopened = Database.open(path)
        try:
            assert (
                reopened.execute(
                    "SELECT COUNT(*) AS n FROM worktree_leases"
                ).fetchone()["n"]
                == lease_rows_before
            )
            assert (
                reopened.execute(
                    "SELECT COUNT(*) AS n FROM subagent_packets"
                ).fetchone()["n"]
                == packet_rows_before
            )
            assert (
                reopened.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
                == event_count_before
            )
            prove_no_conflict(reopened)

            _, reopened_admission = _production_stores(reopened, tiers, freeze_dir)
            decision = reopened_admission.admit(
                session_id=SESSION,
                packet_id=packet.packet_id,
                model="sonnet",
                effort="high",
                tool_use_id="tool-use-clone-child",
            )
            assert decision.allowed is True
            assert (
                reopened.execute(
                    "SELECT COUNT(*) AS n FROM subagent_packets"
                ).fetchone()["n"]
                == packet_rows_before
            )
            assert (
                reopened.execute(
                    "SELECT COUNT(*) AS n FROM worktree_leases"
                ).fetchone()["n"]
                == lease_rows_before
            )
        finally:
            reopened.close()

    def test_distinct_isolated_worktrees_reserve_overlapping_files(
        self,
        database: Database,
        packets: SubagentPackets,
        admission: PacketAdmission,
        tmp_path: Path,
    ) -> None:
        """Retained success coverage (required test 3): two GENUINELY
        distinct, real on-disk worktrees may still reserve overlapping
        ``file:`` scope concurrently."""

        seed_active_cell(database)
        lane_a = tmp_path / "lane-a"
        lane_b = tmp_path / "lane-b"
        lane_a.mkdir()
        lane_b.mkdir()

        blocker = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-isolated-a",
            allowed_files=("src/hermes_orchestrator/shared.py",),
            worktree=str(lane_a),
        )
        packets.reserve(blocker.packet_id, session_id=SESSION, tool_use_id=TOOL_USE_A)

        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-isolated-b",
            allowed_files=("src/hermes_orchestrator/shared.py",),
            worktree=str(lane_b),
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


# ---------------------------------------------------------------------------
# INFRA-371 follow-up correction (Critical): roadmap/binding claims must
# reach conflict comparison canonicalized too -- not only issue-lease and
# packet claims. Proven through the real production entry path
# (``reservation_guard_in`` via ``PacketAdmission.admit``).
# ---------------------------------------------------------------------------


class TestRoadmapAndBindingClaimTypedIdentity:
    """INFRA-371 correction db630835: a roadmap's declared claim and a
    binding's committed snapshot are stored TYPED (``upsert_node_in`` /
    ``bind_node_in`` convert at write time) and compared as typed
    identities by ``build_graph`` -- never re-derived from a path."""

    def test_roadmap_alias_identity_refuses_packet_at_real_path_after_alias_removal(
        self,
        database: Database,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        repo = _real_repo(tmp_path / "repo")
        lane = _linked_worktree(repo, tmp_path / "lane-a", "feature/a")
        alias = tmp_path / "lane-a-link"
        alias.symlink_to(lane, target_is_directory=True)
        seed_active_cell(database)
        seed_admitted_issue(
            database, issue_id="INFRA-371-canon-a", state="in_development"
        )
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        # The roadmap declares the typed identity established from the
        # ALIAS spelling; the packet below is planned at the REAL path.
        alias_identity = compute_git_worktree_identity(str(alias))
        store.upsert_node(
            node_id="roadmap:canon-a-alias",
            project_key=PROJECT_KEY,
            title="canon-a",
            issue_id="INFRA-371-canon-a",
            claims=[alias_identity],
        )
        bind_node(
            database,
            node_id="roadmap:canon-a-alias",
            execution_node="issue:INFRA-371-canon-a",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        alias.unlink()

        packets, admission = _production_stores(database, tiers, freeze_dir)
        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-canon-a-foreign",
            allowed_files=("src/hermes_orchestrator/canon_a.py",),
            worktree=str(lane),
        )
        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is False
        assert node.parked_reason == (
            "worktree conflict with running node issue:INFRA-371-canon-a"
        )
        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert decision.allowed is False
        assert decision.reason == node.parked_reason

    def test_roadmap_declaring_a_packets_exact_stored_path_resolves_through_that_packet(
        self,
        database: Database,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        """The raw ``worktree:<path>`` compatibility spelling resolves,
        at write time, through the packet whose STORED path text equals
        it exactly -- so the roadmap ends up holding that packet's typed
        identity, and the verdict survives the packet's own alias path
        vanishing."""

        repo = _real_repo(tmp_path / "repo")
        lane = _linked_worktree(repo, tmp_path / "lane-b", "feature/b")
        alias = tmp_path / "lane-b-link"
        alias.symlink_to(lane, target_is_directory=True)
        seed_active_cell(database)
        seed_admitted_issue(
            database, issue_id="INFRA-371-canon-b", state="in_development"
        )
        packets, admission = _production_stores(database, tiers, freeze_dir)
        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-canon-b-foreign",
            allowed_files=("src/hermes_orchestrator/canon_b.py",),
            worktree=str(alias),
        )
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_node(
            node_id="roadmap:canon-b-alias",
            project_key=PROJECT_KEY,
            title="canon-b",
            issue_id="INFRA-371-canon-b",
            claims=[f"worktree:{alias}"],
        )
        stored = json.loads(
            database.execute(
                "SELECT claims_json FROM work_nodes WHERE node_id = ?",
                ("roadmap:canon-b-alias",),
            ).fetchone()["claims_json"]
        )
        assert stored == [compute_git_worktree_identity(str(lane))]
        bind_node(
            database,
            node_id="roadmap:canon-b-alias",
            execution_node="issue:INFRA-371-canon-b",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        alias.unlink()

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is False
        assert node.parked_reason == (
            "worktree conflict with running node issue:INFRA-371-canon-b"
        )
        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert decision.allowed is False
        assert decision.reason == node.parked_reason

    def test_binding_committed_claims_keep_the_typed_identity_after_narrowing(
        self,
        database: Database,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Isolates ``committed_claims`` (``work_node_bindings.
        claims_json``): the roadmap's OWN declared scope is narrowed away
        from the worktree, but the BINDING retains the typed identity
        (Sol correction on 86fdbd2) while its issue occupies its lane --
        and it still refuses a packet planned at the real checkout after
        the alias the identity was established from is gone."""

        repo = _real_repo(tmp_path / "repo")
        lane = _linked_worktree(repo, tmp_path / "lane-c", "feature/c")
        alias = tmp_path / "lane-c-link"
        alias.symlink_to(lane, target_is_directory=True)
        seed_active_cell(database)
        seed_admitted_issue(
            database, issue_id="INFRA-371-canon-c", state="in_development"
        )
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        alias_identity = compute_git_worktree_identity(str(alias))
        store.upsert_node(
            node_id="roadmap:canon-c-alias",
            project_key=PROJECT_KEY,
            title="canon-c",
            issue_id="INFRA-371-canon-c",
            claims=[alias_identity],
        )
        bind_node(
            database,
            node_id="roadmap:canon-c-alias",
            execution_node="issue:INFRA-371-canon-c",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        alias.unlink()
        store.upsert_node(
            node_id="roadmap:canon-c-alias",
            project_key=PROJECT_KEY,
            title="canon-c",
            issue_id="INFRA-371-canon-c",
            claims=[],
        )
        bind_node(
            database,
            node_id="roadmap:canon-c-alias",
            execution_node="issue:INFRA-371-canon-c",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
        held = json.loads(
            database.execute(
                "SELECT claims_json FROM work_node_bindings WHERE node_id = ?",
                ("roadmap:canon-c-alias",),
            ).fetchone()["claims_json"]
        )
        assert held == [alias_identity]

        packets, admission = _production_stores(database, tiers, freeze_dir)
        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-canon-c-foreign",
            allowed_files=("src/hermes_orchestrator/canon_c.py",),
            worktree=str(lane),
        )
        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is False
        assert node.parked_reason == (
            "worktree conflict with running node issue:INFRA-371-canon-c"
        )
        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert decision.allowed is False
        assert decision.reason == node.parked_reason


class TestPreCorrectionPacketRowsAtAdmission:
    """INFRA-371 correction 18656c91, required test 4 at the admission
    surface: a ``subagent_packets`` row written BEFORE migration 0116
    (``worktree_identity IS NULL``) is backfilled deterministically by
    the explicit, standalone maintenance operation -- never as a side
    effect of a graph read any more (P2/P3) -- to its real minted
    ``wt:phys:<uuid>`` identity whether its path is still a git checkout
    or an existing non-git directory, and only ``wt:legacy:<packet_id>``
    when the path does not exist at all -- and an unprovable holder makes
    every admission that would have to be proven distinct from it refuse
    typed, with zero writes."""

    def _seed_pre_correction_packet(
        self, database: Database, *, packet_id: str, issue_id: str, worktree: str
    ) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO subagent_packets("
                "packet_id, issue_id, project_key, cell_id, session_id, "
                "generation, model_tier, effort, allowed_files_json, "
                "worktree, depends_on_json, red_test, verification_json, "
                "invariants, resource_note, state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 1, 'sonnet', 'high', ?, ?, '[]', "
                "'t', '[]', 'inv', 'note', 'reserved', ?, ?)",
                (
                    packet_id,
                    issue_id,
                    PROJECT_KEY,
                    CELL_ID,
                    SESSION,
                    json.dumps(["src/hermes_orchestrator/legacy.py"]),
                    worktree,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )

    def test_provable_pre_correction_row_backfills_once_and_conflicts_by_identity(
        self,
        database: Database,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        repo = _real_repo(tmp_path / "repo")
        lane = _linked_worktree(repo, tmp_path / "lane", "feature/legacy")
        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-371-old", state="in_development")
        self._seed_pre_correction_packet(
            database, packet_id="pre116-provable", issue_id="INFRA-371-old",
            worktree=str(lane),
        )
        packets, admission = _production_stores(database, tiers, freeze_dir)
        alias = tmp_path / "lane-link"
        alias.symlink_to(lane, target_is_directory=True)
        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-new",
            allowed_files=("src/hermes_orchestrator/new.py",),
            worktree=str(alias),
        )
        assert (
            database.execute(
                "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
                ("pre116-provable",),
            ).fetchone()["worktree_identity"]
            is None
        )
        expected_identity = compute_git_worktree_identity(str(lane))

        # A graph read never backfills any more (correction 18656c91
        # P2/P3) -- the explicit, standalone maintenance call converts
        # the pre-correction row first.
        assert backfill_worktree_identities(database, PROJECT_KEY) == 1
        backfilled = database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
            ("pre116-provable",),
        ).fetchone()["worktree_identity"]
        assert backfilled == expected_identity

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.parked_reason == "worktree conflict with running packet pre116-p"
        # Idempotent: a second backfill call (and one after the checkout
        # is gone) writes nothing and answers identically.
        changes_before = database._connection.total_changes
        alias.unlink()
        _run_git(("worktree", "remove", "--force", str(lane)), repo)
        assert backfill_worktree_identities(database, PROJECT_KEY) == 0
        assert database._connection.total_changes == changes_before
        graph_again = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        assert database._connection.total_changes == changes_before
        node_again = _node(graph_again, packet_node_id(candidate.packet_id))
        assert node_again.parked_reason == node.parked_reason
        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert decision.allowed is False
        assert decision.reason == node.parked_reason

    def test_unprovable_pre_correction_row_refuses_admission_typed_with_zero_writes(
        self,
        database: Database,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        # INFRA-371 correction 18656c91: an EXISTING non-git directory
        # now backfills to a provable minted ``wt:phys:`` identity, not
        # ``wt:legacy:`` -- only a path that does not exist AT ALL is
        # fundamentally unprovable at backfill.
        gone = tmp_path / "never-existed"
        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-371-old", state="in_development")
        self._seed_pre_correction_packet(
            database, packet_id="pre116-unprovable", issue_id="INFRA-371-old",
            worktree=str(gone),
        )
        repo = _real_repo(tmp_path / "repo")
        lane = _linked_worktree(repo, tmp_path / "lane", "feature/new")
        packets, admission = _production_stores(database, tiers, freeze_dir)
        candidate = create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-new",
            allowed_files=("src/hermes_orchestrator/new.py",),
            worktree=str(lane),
        )

        # A graph read never backfills any more (correction 18656c91
        # P2/P3): ``build_graph`` still falls back to this row's own
        # ``wt:legacy:<packet_id>`` transiently (unaffected), but the
        # DURABLE column stays NULL until the explicit, standalone
        # maintenance call converts it.
        assert backfill_worktree_identities(database, PROJECT_KEY) == 1
        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        assert (
            database.execute(
                "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
                ("pre116-unprovable",),
            ).fetchone()["worktree_identity"]
            == "wt:legacy:pre116-unprovable"
        )
        node = _node(graph, packet_node_id(candidate.packet_id))
        assert node.dispatch_eligible is False
        assert node.parked_reason is not None
        assert node.parked_reason.startswith("worktree_identity_unprovable")
        assert select_dispatch(graph).selected == ()

        before = (
            dict(
                database.execute(
                    "SELECT * FROM subagent_packets WHERE packet_id = ?",
                    (candidate.packet_id,),
                ).fetchone()
            ),
            database.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            database.execute("SELECT COUNT(*) FROM dispatch_windows").fetchone()[0],
        )
        decision = admission.admit(
            session_id=SESSION,
            packet_id=candidate.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert decision.allowed is False
        assert decision.reason.startswith("worktree_identity_unprovable")
        after = (
            dict(
                database.execute(
                    "SELECT * FROM subagent_packets WHERE packet_id = ?",
                    (candidate.packet_id,),
                ).fetchone()
            ),
            database.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            database.execute("SELECT COUNT(*) FROM dispatch_windows").fetchone()[0],
        )
        assert after == before
        # Never silently matched either: the legacy holder is not
        # reported as a plain worktree conflict, only as unprovable.
        assert "worktree conflict" not in decision.reason


# --- INFRA-371 correction 34c0d70b (Sol packet 1, critical), required ---------
# test 3: after the retarget interleaving and marker loss, one physical
# checkout is never selected twice. ------------------------------------------


def test_retarget_interleaving_then_marker_loss_never_selects_one_checkout_twice(
    database: Database,
    tiers: dict[str, ModelTier],
    freeze_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sol's end state: a packet planned through an alias of checkout A
    (ONE coherent pair: A's key beside A's identity); a second create
    through the same alias, retargeted to checkout B between resolution
    and the INSERT, refused typed ``checkout_moved`` with zero writes
    (never A's key beside B's identity). Then A's marker is removed and
    the database reopened: a further create AT A finds the durable seed
    by A's own ``checkout_key`` and reseeds A's identity -- never a
    second identity for the same checkout -- so ``build_graph``,
    ``select_dispatch``, ``reservation_guard_in`` and
    ``PacketAdmission`` all treat the two packets as one physical
    checkout: once the first is reserved, the second is parked, never
    selected, never admitted, with no writes on refusal. A third packet
    through the alias (now stably B) carries B's own coherent pair and
    is independently selectable."""

    seed_active_cell(database)
    repo = _real_repo(tmp_path / "repo")
    lane_a = _linked_worktree(repo, tmp_path / "lane-a", "feature/lane-a")
    lane_b = _linked_worktree(repo, tmp_path / "lane-b", "feature/lane-b")
    alias = tmp_path / "alias"
    alias.symlink_to(lane_a, target_is_directory=True)
    packets, _admission = _production_stores(database, tiers, freeze_dir)

    first = create_packet(
        packets,
        database=database,
        issue_id="INFRA-371-mv-a",
        allowed_files=("src/hermes_orchestrator/mv_a.py",),
        worktree=str(alias),
    )
    identity_a = compute_git_worktree_identity(str(lane_a))
    first_row = database.execute(
        "SELECT worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        (first.packet_id,),
    ).fetchone()
    assert first_row["worktree_identity"] == identity_a
    assert first_row["checkout_key"] == str(lane_a.resolve())

    # The interleaving: retarget the alias to B after resolution, before
    # the INSERT -- typed zero-write refusal, never a split pair.
    original = subagent_packets_module.resolve_checkout_for_write
    retarget = {"armed": True}

    def resolve_then_retarget(connection, path, compute, **kwargs):
        resolved = original(connection, path, compute, **kwargs)
        if retarget["armed"]:
            retarget["armed"] = False
            alias.unlink()
            alias.symlink_to(lane_b, target_is_directory=True)
        return resolved

    monkeypatch.setattr(
        subagent_packets_module, "resolve_checkout_for_write", resolve_then_retarget
    )
    rows_before = database.scalar("SELECT COUNT(*) FROM subagent_packets")
    events_before = database.scalar("SELECT COUNT(*) FROM events")
    with pytest.raises(subagent_packets_module.PacketRefused) as excinfo:
        create_packet(
            packets,
            database=database,
            issue_id="INFRA-371-mv-b",
            allowed_files=("src/hermes_orchestrator/mv_b.py",),
            worktree=str(alias),
        )
    assert excinfo.value.code == "checkout_moved"
    assert database.scalar("SELECT COUNT(*) FROM subagent_packets") == rows_before
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before
    identities = {
        str(row["worktree_identity"])
        for row in database.execute(
            "SELECT worktree_identity FROM subagent_packets"
        ).fetchall()
    }
    assert identities == {identity_a}

    # Marker loss at A, then a genuine reopen: the durable seed (keyed on
    # A's own realpath) prevents a second identity for the same checkout.
    marker_dir = Path(
        subprocess.run(
            ("git", "rev-parse", "--git-dir"),
            cwd=lane_a,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    if not marker_dir.is_absolute():
        marker_dir = lane_a / marker_dir
    (marker_dir / "hermes-worktree-identity").unlink()
    path = database.path
    database.close()
    reopened = Database.open(path)
    try:
        reopened_packets, reopened_admission = _production_stores(
            reopened, tiers, freeze_dir
        )
        second = create_packet(
            reopened_packets,
            database=reopened,
            issue_id="INFRA-371-mv-c",
            allowed_files=("src/hermes_orchestrator/mv_c.py",),
            worktree=str(lane_a),
        )
        second_row = reopened.execute(
            "SELECT worktree_identity, checkout_key FROM subagent_packets "
            "WHERE packet_id = ?",
            (second.packet_id,),
        ).fetchone()
        assert second_row["worktree_identity"] == identity_a
        assert second_row["checkout_key"] == first_row["checkout_key"]
        assert (
            reopened.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'subagent_packet.identity_reseeded'"
            )
            == 1
        )

        admitted = reopened_admission.admit(
            session_id=SESSION,
            packet_id=first.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id="tool-use-mv-1",
        )
        assert admitted.allowed is True
        expected_reason = (
            f"worktree conflict with running packet {first.packet_id[:8]}"
        )

        graph = build_graph(
            reopened, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(second.packet_id))
        assert node.dispatch_eligible is False
        assert node.parked_reason == expected_reason
        selection = select_dispatch(graph)
        assert packet_node_id(second.packet_id) not in selection.selected
        with reopened.transaction() as connection:
            assert (
                reservation_guard_in(
                    connection,
                    project_key=PROJECT_KEY,
                    issue_id="INFRA-371-mv-c",
                    packet_id=second.packet_id,
                    now=NOW,
                    slot_limit=MAX_ACTIVE_CHILDREN,
                )
                == expected_reason
            )
        before_rows = [
            tuple(row)
            for row in reopened.execute(
                "SELECT * FROM subagent_packets ORDER BY packet_id"
            ).fetchall()
        ]
        before_events = reopened.scalar("SELECT COUNT(*) FROM events")
        decision = reopened_admission.admit(
            session_id=SESSION,
            packet_id=second.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id="tool-use-mv-2",
        )
        assert decision.allowed is False
        assert decision.reason == expected_reason
        assert [
            tuple(row)
            for row in reopened.execute(
                "SELECT * FROM subagent_packets ORDER BY packet_id"
            ).fetchall()
        ] == before_rows
        assert reopened.scalar("SELECT COUNT(*) FROM events") == before_events
        reserved = [
            str(row["packet_id"])
            for row in reopened.execute(
                "SELECT packet_id FROM subagent_packets WHERE state = 'reserved'"
            ).fetchall()
        ]
        assert reserved == [first.packet_id]

        # The alias now stably names B: a packet through it carries B's
        # own coherent pair and is selectable independently of A.
        third = create_packet(
            reopened_packets,
            database=reopened,
            issue_id="INFRA-371-mv-d",
            allowed_files=("src/hermes_orchestrator/mv_d.py",),
            worktree=str(alias),
        )
        third_row = reopened.execute(
            "SELECT worktree_identity, checkout_key FROM subagent_packets "
            "WHERE packet_id = ?",
            (third.packet_id,),
        ).fetchone()
        identity_b = compute_git_worktree_identity(str(lane_b))
        assert identity_b != identity_a
        assert third_row["worktree_identity"] == identity_b
        assert third_row["checkout_key"] == str(lane_b.resolve())
        graph = build_graph(
            reopened, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        assert _node(graph, packet_node_id(third.packet_id)).dispatch_eligible is True
        selection = select_dispatch(graph)
        assert packet_node_id(third.packet_id) in selection.selected
        assert packet_node_id(second.packet_id) not in selection.selected
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# INFRA-313 (slice C): the reviewer-return rework packet is the parent's
# CONTINUATION -- reservable on the parent's own lane through the one
# production reservation authority (``PacketAdmission.admit`` ->
# ``reservation_guard_in`` -> ``SubagentPackets.reserve``), parked typed
# on capacity or a busy lane, while INFRA-371's rule for an ORDINARY
# child on the parent's lane (``TestSameIssueWorktreeIdentity`` above)
# stays exactly as it is.
# ---------------------------------------------------------------------------


def _deliver_rework_on_lane(
    database: Database,
    tmp_path: Path,
    *,
    issue_id: str = "INFRA-313",
    correction_id: str = "corr-1",
    seed: bool = True,
    source: str = "codex_review",
    reviewed_sha: str = "a" * 40,
) -> str:
    """The PRODUCTION delivery (``LeadCorrectionOutbox.deliver``, the same
    ``deliver_in`` every corrections_required verdict runs) against an
    in-development issue, the seat's active DEVELOPMENT cell (the row
    ``PacketAdmission`` authorizes ``SESSION`` through) and the issue
    lane's live lease at a real directory. Returns the lane path."""

    from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
    from hermes_orchestrator.verdicts import CorrectionPacket

    lane = tmp_path / f"lane-{issue_id.lower()}"
    lane.mkdir(exist_ok=True)
    if seed:
        seed_admitted_issue(database, issue_id=issue_id, state="in_development")
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "lane_role, created_at, updated_at) VALUES "
                "(?, ?, 'active', 'max-c', ?, 'development', ?, ?)",
                (CELL_ID, PROJECT_KEY, SESSION, NOW.isoformat(), NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, branch, "
                "remote, state, acquired_at, updated_at, worktree_identity) "
                "VALUES (?, ?, ?, '/repo', ?, 'feature/x', 'origin', 'active', "
                "?, ?, ?)",
                (
                    f"lease-{issue_id}",
                    PROJECT_KEY,
                    issue_id,
                    str(lane),
                    NOW.isoformat(),
                    NOW.isoformat(),
                    text_worktree_identity(str(lane)),
                ),
            )
    outbox = LeadCorrectionOutbox(
        database=database,
        events=EventStore(database),
        project_for_issue=lambda _issue: PROJECT_KEY,
        now=lambda: NOW,
        ids=lambda: correction_id,
    )
    outbox.deliver(
        issue_id,
        (
            CorrectionPacket(
                severity="Critical",
                repository="j-paterson/demo",
                branch="feature/x",
                pr_number=14,
                reviewed_sha=reviewed_sha,
                evidence="tests fail",
                acceptance_criterion="tests pass",
                required_correction="fix",
                required_tests=("tests/test_fix.py::test_fix",),
            ),
        ),
        source=source,
    )
    return str(lane)


def _ledger_snapshot(database: Database) -> tuple[list[dict], int, int]:
    packets = [
        dict(row)
        for row in database.execute(
            "SELECT * FROM subagent_packets ORDER BY packet_id"
        ).fetchall()
    ]
    events = int(database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"])
    windows = int(
        database.execute("SELECT COUNT(*) AS n FROM dispatch_windows").fetchone()["n"]
    )
    return packets, events, windows


class TestReworkContinuationAdmission:
    def test_a_free_slot_reserves_the_rework_packet_on_its_lane_and_starts_the_child(
        self,
        database: Database,
        admission: PacketAdmission,
        packets: SubagentPackets,
        tmp_path: Path,
    ) -> None:
        from hermes_orchestrator.control_operations import ControlOperations
        from hermes_orchestrator.execution_occupancy import active_workers
        from hermes_orchestrator.lead_children import LeadChildTracker

        lane = _deliver_rework_on_lane(database, tmp_path)
        packet_id = "rework:corr-1"
        stored = packets.get(packet_id)
        assert stored.worktree == lane and stored.state == "planned"

        # The graph every dispatch owner re-proves: eligible and selected.
        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id(packet_id))
        assert node.dispatch_eligible is True and node.parked_reason is None
        assert node.node_id in select_dispatch(graph).selected

        decision = admission.admit(
            session_id=SESSION,
            packet_id=packet_id,
            model="sonnet",
            effort="medium",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is True, decision.reason
        assert decision.reason == "reserved"
        assert decision.bound_node_id == issue_node_id("INFRA-313")
        row = database.execute(
            "SELECT state, tool_use_id FROM subagent_packets WHERE packet_id = ?",
            (packet_id,),
        ).fetchone()
        assert row["state"] == "reserved" and row["tool_use_id"] == TOOL_USE_A
        assert active_workers(database, project_key=PROJECT_KEY).count == 1

        # The existing child-start path pairs the execution with the
        # reservation by ``tool_use_id``: still ONE worker, the packet
        # node is running, the lane is occupied by the continuation.
        tracker = LeadChildTracker(
            database,
            control=ControlOperations(
                database, events=EventStore(database), now=lambda: NOW
            ),
            now=lambda: NOW,
        )
        assert tracker.child_started(
            SESSION, "rework-child", spawn_tool_use_id=TOOL_USE_A
        )
        started = database.execute(
            "SELECT state, tool_use_id FROM lead_children WHERE child_id = ?",
            ("rework-child",),
        ).fetchone()
        assert started["state"] == "started" and started["tool_use_id"] == TOOL_USE_A
        running = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        assert running.active_worker_count == 1
        assert _node(running, packet_node_id(packet_id)).state == "running"
        assert packet_node_id(packet_id) in running.running

    def test_with_every_slot_occupied_admission_parks_the_rework_packet_on_capacity(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        from tests.test_project_work_graph import seed_started_execution

        _deliver_rework_on_lane(database, tmp_path)
        seed_started_execution(
            database, session_id=SESSION, child_id="busy", tool_use_id="tool-busy"
        )
        admission = PacketAdmission(
            database,
            packets=packets,
            tiers=tiers,
            freeze_dir=freeze_dir,
            now=lambda: NOW,
            slot_limit=lambda _project: 1,
        )
        before = _ledger_snapshot(database)

        graph = build_graph(database, PROJECT_KEY, now=NOW, slot_limit=1)
        node = _node(graph, packet_node_id("rework:corr-1"))
        assert node.parked_reason == "child slots exhausted (1/1)"
        assert node.dispatch_eligible is False

        decision = admission.admit(
            session_id=SESSION,
            packet_id="rework:corr-1",
            model="sonnet",
            effort="medium",
            tool_use_id=TOOL_USE_A,
        )

        assert decision.allowed is False
        # ``reserve``'s own capacity CAS (the same ``active_workers``
        # count under the same limit) refuses before the graph guard
        # runs -- exactly as ``test_d_child_slots_exhausted`` pins for
        # every other packet; both are the typed capacity park.
        assert decision.reason == "active child limit reached (1)"
        assert _ledger_snapshot(database) == before

    def test_a_second_rework_packet_is_refused_lane_busy_while_the_first_is_reserved(
        self,
        database: Database,
        admission: PacketAdmission,
        tmp_path: Path,
    ) -> None:
        _deliver_rework_on_lane(database, tmp_path)
        _deliver_rework_on_lane(
            database,
            tmp_path,
            correction_id="corr-2",
            seed=False,
            source="ci_failure",
            reviewed_sha="b" * 40,
        )
        first = admission.admit(
            session_id=SESSION,
            packet_id="rework:corr-1",
            model="sonnet",
            effort="medium",
            tool_use_id=TOOL_USE_A,
        )
        assert first.allowed is True
        before = _ledger_snapshot(database)

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        node = _node(graph, packet_node_id("rework:corr-2"))
        assert node.parked_reason == "lane busy with packet rework:corr-1"
        assert node.dispatch_eligible is False

        second = admission.admit(
            session_id=SESSION,
            packet_id="rework:corr-2",
            model="sonnet",
            effort="medium",
            tool_use_id=TOOL_USE_B,
        )

        assert second.allowed is False
        assert second.reason == "lane busy with packet rework:corr-1"
        assert _ledger_snapshot(database) == before

    def test_an_ordinary_child_on_the_parents_lane_is_refused_beside_the_continuation(
        self,
        database: Database,
        admission: PacketAdmission,
        packets: SubagentPackets,
        tmp_path: Path,
    ) -> None:
        """INFRA-371 regression, on the SAME lane the continuation is
        eligible on: an ordinary child packet planned there (the
        production ``create``) is refused as a cross-executor conflict
        with zero writes, while the rework packet beside it admits."""

        lane = _deliver_rework_on_lane(database, tmp_path)
        child = create_packet(
            packets,
            database=database,
            issue_id="INFRA-313",
            allowed_files=("src/hermes_orchestrator/child.py",),
            worktree=lane,
        )
        before = _ledger_snapshot(database)

        graph = build_graph(
            database, PROJECT_KEY, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )
        expected = f"worktree conflict with running node {issue_node_id('INFRA-313')}"
        assert _node(graph, packet_node_id(child.packet_id)).parked_reason == expected
        assert _node(graph, packet_node_id("rework:corr-1")).dispatch_eligible is True

        refused = admission.admit(
            session_id=SESSION,
            packet_id=child.packet_id,
            model="sonnet",
            effort="high",
            tool_use_id=TOOL_USE_A,
        )
        assert refused.allowed is False and refused.reason == expected
        assert _ledger_snapshot(database) == before

        admitted = admission.admit(
            session_id=SESSION,
            packet_id="rework:corr-1",
            model="sonnet",
            effort="medium",
            tool_use_id=TOOL_USE_B,
        )
        assert admitted.allowed is True, admitted.reason


class TestCorrectionShareReservation:
    """INFRA-601 correction 62e69fab packet 4: the correction share is a
    reservation rule. A correction packet the selection deferred for the
    share is refused ``correction_share_full`` with zero writes, naming
    the waiting work and ``work-graph show``; once that work binds, the
    same reservation succeeds."""

    def test_a_deferred_correction_is_refused_until_the_ready_issue_binds(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        from hermes_orchestrator.domain import IssueState
        from hermes_orchestrator.packet_admission import CORRECTION_SHARE_FULL
        from hermes_orchestrator.queue import QueueService
        from hermes_orchestrator.refusals import REFUSALS, render_clear
        from hermes_orchestrator.scheduler import (
            CORRECTION_SHARE_SKIP,
            work_graph_command,
        )

        # Two corrections, each on its own in-development issue's lane,
        # through the production delivery; one ready queued issue.
        _deliver_rework_on_lane(
            database, tmp_path, issue_id="INFRA-6011", correction_id="corr-6011"
        )
        second_lane = tmp_path / "lane-infra-6012"
        second_lane.mkdir()
        seed_admitted_issue(database, issue_id="INFRA-6012", state="in_development")
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, branch, "
                "remote, state, acquired_at, updated_at, worktree_identity) "
                "VALUES (?, ?, ?, '/repo', ?, 'feature/y', 'origin', 'active', "
                "?, ?, ?)",
                (
                    "lease-INFRA-6012",
                    PROJECT_KEY,
                    "INFRA-6012",
                    str(second_lane),
                    NOW.isoformat(),
                    NOW.isoformat(),
                    text_worktree_identity(str(second_lane)),
                ),
            )
        _deliver_rework_on_lane(
            database,
            tmp_path,
            issue_id="INFRA-6012",
            correction_id="corr-6012",
            seed=False,
            source="ci_failure",
            reviewed_sha="b" * 40,
        )
        seed_admitted_issue(database, issue_id="INFRA-6019", state="queued")
        admission = PacketAdmission(
            database,
            packets=packets,
            tiers=tiers,
            freeze_dir=freeze_dir,
            now=lambda: NOW,
            slot_limit=lambda _project: 2,
        )

        # Two free slots, other ready work: corrections may take one.
        graph = build_graph(database, PROJECT_KEY, now=NOW, slot_limit=2)
        selection = select_dispatch(graph)
        first = packet_node_id("rework:corr-6011")
        deferred = packet_node_id("rework:corr-6012")
        assert selection.selected == (first, issue_node_id("INFRA-6019"))
        assert selection.skipped[deferred].startswith(CORRECTION_SHARE_SKIP)
        assert _node(graph, deferred).dispatch_eligible is True
        before = _ledger_snapshot(database)

        refused = admission.admit(
            session_id=SESSION,
            packet_id="rework:corr-6012",
            model="sonnet",
            effort="medium",
            tool_use_id=TOOL_USE_B,
        )

        assert refused.allowed is False
        assert refused.reason.startswith(
            f"{CORRECTION_SHARE_FULL}: {CORRECTION_SHARE_SKIP}: "
        )
        assert f"waiting to bind: {issue_node_id('INFRA-6019')};" in refused.reason
        assert refused.reason.endswith(f"see {work_graph_command(PROJECT_KEY)}")
        assert CORRECTION_SHARE_FULL in REFUSALS
        assert work_graph_command(PROJECT_KEY) in str(
            render_clear(CORRECTION_SHARE_FULL, project=PROJECT_KEY)
        )
        assert _ledger_snapshot(database) == before
        assert packets.get("rework:corr-6012").state == "planned"

        # The ready issue binds (queued -> in_development): no other ready
        # work waits, so the share no longer applies.
        events = EventStore(database)
        queue = QueueService(database, events, [PROJECT_KEY], now=lambda: NOW)
        assert queue.transition_if(
            "INFRA-6019",
            IssueState.IN_DEVELOPMENT,
            from_states={IssueState.QUEUED},
            actor="test",
            reason="the ready issue binds",
        )

        admitted = admission.admit(
            session_id=SESSION,
            packet_id="rework:corr-6012",
            model="sonnet",
            effort="medium",
            tool_use_id=TOOL_USE_B,
        )
        assert admitted.allowed is True, admitted.reason
        assert packets.get("rework:corr-6012").state == "reserved"

    def test_a_refused_correction_is_renudged_once_after_the_waiting_work_binds(
        self,
        database: Database,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Critique I2, slot_limit 2: correction B is nudged, then deferred
        by the share when ready issue I arrives, and its reservation is
        refused ``correction_share_full`` (zero writes). I binds (its work
        claim opens) and later a slot frees: B is selected again and is
        re-nudged exactly once; a replay mints nothing more. A correction's
        own reservation (A's) never re-arms B."""

        from hermes_orchestrator.domain import IssueState
        from hermes_orchestrator.lead_wakes import LeadTerminalWakes
        from hermes_orchestrator.packet_admission import CORRECTION_SHARE_FULL
        from hermes_orchestrator.queue import QueueService
        from hermes_orchestrator.work_claims import WorkClaims

        _deliver_rework_on_lane(
            database, tmp_path, issue_id="INFRA-6011", correction_id="corr-6011"
        )
        second_lane = tmp_path / "lane-infra-6012"
        second_lane.mkdir()
        seed_admitted_issue(database, issue_id="INFRA-6012", state="in_development")
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, branch, "
                "remote, state, acquired_at, updated_at, worktree_identity) "
                "VALUES (?, ?, ?, '/repo', ?, 'feature/y', 'origin', 'active', "
                "?, ?, ?)",
                (
                    "lease-INFRA-6012",
                    PROJECT_KEY,
                    "INFRA-6012",
                    str(second_lane),
                    NOW.isoformat(),
                    NOW.isoformat(),
                    text_worktree_identity(str(second_lane)),
                ),
            )
        _deliver_rework_on_lane(
            database,
            tmp_path,
            issue_id="INFRA-6012",
            correction_id="corr-6012",
            seed=False,
            source="ci_failure",
            reviewed_sha="b" * 40,
        )
        # The seat is idle: a Stop after its last turn start.
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO events(event_id, event_type, aggregate_type, "
                "aggregate_id, occurred_at, actor, payload_json) VALUES "
                "('evt-stop-6012', 'lead_turn.stopped', 'lead_session', ?, ?, "
                "'lead', '{}')",
                (SESSION, NOW.isoformat()),
            )
        events = EventStore(database)
        serial = iter(f"wake-i2-{index}" for index in range(1, 100))
        wakes = LeadTerminalWakes(
            database=database, events=events, now=lambda: NOW, ids=lambda: next(serial)
        )
        admission = PacketAdmission(
            database,
            packets=packets,
            tiers=tiers,
            freeze_dir=freeze_dir,
            now=lambda: NOW,
            slot_limit=lambda _project: 2,
        )
        first = packet_node_id("rework:corr-6011")
        deferred = packet_node_id("rework:corr-6012")

        def nudges(node_id: str) -> list[str]:
            return [
                str(row["turn_key"])
                for row in database.execute(
                    "SELECT turn_key FROM lead_terminal_wakes WHERE turn_key "
                    "LIKE ? ORDER BY rowid",
                    (f"slot-refill:{node_id}#%",),
                ).fetchall()
            ]

        def sweep() -> list[str]:
            minted = wakes.commit_slot_refill(PROJECT_KEY, slot_limit=2)
            for wake in minted:
                wakes.mark_delivered(wake.wake_id, consumer="test")
            return [wake.turn_key for wake in minted]

        # No other ready work: both corrections are selected and nudged.
        assert sorted(sweep()) == [
            f"slot-refill:{first}#1",
            f"slot-refill:{deferred}#1",
        ]

        # Ready issue I arrives: the share defers B; its reservation refuses.
        seed_admitted_issue(database, issue_id="INFRA-6019", state="queued")
        refused = admission.admit(
            session_id=SESSION,
            packet_id="rework:corr-6012",
            model="sonnet",
            effort="medium",
            tool_use_id=TOOL_USE_B,
        )
        assert refused.allowed is False
        assert refused.reason.startswith(f"{CORRECTION_SHARE_FULL}: ")
        assert sweep() == [f"slot-refill:{issue_node_id('INFRA-6019')}#1"]
        # A (a correction) is reserved: that never re-arms B.
        reserved = admission.admit(
            session_id=SESSION,
            packet_id="rework:corr-6011",
            model="sonnet",
            effort="medium",
            tool_use_id=TOOL_USE_A,
        )
        assert reserved.allowed is True, reserved.reason
        assert sweep() == []

        # I binds: its work claim opens, it leaves the ready queue and its
        # worker takes the other slot.
        queue = QueueService(database, events, [PROJECT_KEY], now=lambda: NOW)
        with database.transaction() as connection:
            WorkClaims(database, events=events, now=lambda: NOW).open_in(
                connection,
                project_key=PROJECT_KEY,
                issue_id="INFRA-6019",
                cell_id=CELL_ID,
                role="development",
            )
            connection.execute(
                "INSERT INTO lead_children(session_id, child_id, state, "
                "started_at) VALUES (?, 'child-6019', 'started', ?)",
                (SESSION, NOW.isoformat()),
            )
        assert queue.transition_if(
            "INFRA-6019",
            IssueState.IN_DEVELOPMENT,
            from_states={IssueState.QUEUED},
            actor="test",
            reason="the ready issue binds",
        )
        assert sweep() == []
        assert nudges(deferred) == [f"slot-refill:{deferred}#1"]

        # A slot frees: B is selected again and re-nudged exactly once.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_children SET state = 'completed', completed_at = ? "
                "WHERE child_id = 'child-6019'",
                (NOW.isoformat(),),
            )
        assert sweep() == [f"slot-refill:{deferred}#2"]
        # Replay: nothing more.
        assert sweep() == []
        assert sweep() == []
        assert nudges(deferred) == [
            f"slot-refill:{deferred}#1",
            f"slot-refill:{deferred}#2",
        ]
