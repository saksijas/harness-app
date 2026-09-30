"""Project work graph tests (INFRA-253)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import (
    bind_node,
    format_issue_worktree_identity,
    format_phys_worktree_identity,
    scope_hash,
    transfer_resources,
)
from hermes_orchestrator.operator_decisions import (
    PRODUCT_DECISION_CATEGORY,
    DecisionOption,
    DecisionRequest,
    OperatorDecisions,
)
from hermes_orchestrator.project_pauses import ProjectPause, ProjectPauses
from hermes_orchestrator.project_work_graph import (
    ISSUE_ACTIVE,
    ISSUE_TERMINAL,
    ISSUE_UNKNOWN,
    NODE_TERMINAL,
    REVIEW_READINESS_BLOCKING_PREFIXES,
    ROADMAP_STATES,
    DependencyReadiness,
    ExecutionIdentity,
    PacketParentConflict,
    ReviewReadiness,
    WorkEdgeForeignOwner,
    WorkGraphStore,
    assert_edge_pair_owner_in,
    build_graph,
    classify_packet_parent_in,
    issue_dependency_readiness,
    issue_execution_active,
    issue_node_id,
    packet_node_id,
    parse_packet_parent_conflict,
    review_readiness,
    roadmap_node_id,
)
from hermes_orchestrator.scheduler import graph_snapshot, select_dispatch
from hermes_orchestrator.subagent_packets import MAX_ACTIVE_CHILDREN, SubagentPackets

PROJECT = "demo"
NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=UTC)


def text_worktree_identity(path: str) -> str:
    """Test double for the write-boundary identity seam
    (``SubagentPackets(worktree_identity=...)``/``WorktreeLeases(
    worktree_identity=...)``, ``seed_packet``/``seed_lease`` below):
    a typed ``wt:phys:`` identity derived from the path TEXT alone --
    never the filesystem -- so a fixture's fake ``/work/...`` path gets a
    stable identity, identical text gets the identical identity, and
    different text a different one. Every test about REAL alias
    convergence or the unprovable refusal uses the production default
    (``compute_worktree_identity``) against a real checkout instead,
    never this double."""

    digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:16]
    return format_phys_worktree_identity(digest)


#: ``seed_packet``/``seed_lease`` sentinel: derive the identity with
#: :func:`text_worktree_identity` from the seeded path text.
AUTO_IDENTITY = "auto"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def seed_issue(
    database: Database,
    issue_id: str,
    *,
    state: str,
    project_key: str = PROJECT,
    priority: int = 1,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                issue_id,
                project_key,
                priority,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def seed_packet(
    database: Database,
    packet_id: str,
    *,
    issue_id: str,
    state: str,
    allowed_files: list[str] | None = None,
    worktree: str | None = None,
    depends_on: list[str] | None = None,
    session_id: str = "session-1",
    model_tier: str = "sonnet",
    project_key: str = PROJECT,
    cell_id: str = "cell-1",
    worktree_identity: str | None = AUTO_IDENTITY,
    resource_note: str = "note",
    tool_use_id: str | None = None,
) -> None:
    """``worktree_identity`` (INFRA-371 correction db630835): the stored
    typed identity -- :data:`AUTO_IDENTITY` (default) derives it from the
    seeded path text via :func:`text_worktree_identity`; an explicit
    typed string is stored verbatim; ``None`` seeds a PRE-CORRECTION row
    (``worktree_identity IS NULL``) for the compatibility backfill.
    ``resource_note``/``tool_use_id`` (INFRA-313 slice C): the stored
    note (a continuation marker) and the invocation a reservation was
    bound to (joined to ``lead_children`` by ``build_graph``)."""

    stored_worktree = worktree or f"/tmp/lane-{packet_id}"
    if worktree_identity == AUTO_IDENTITY:
        worktree_identity = text_worktree_identity(stored_worktree)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO subagent_packets("
            "packet_id, issue_id, project_key, cell_id, session_id, "
            "generation, model_tier, effort, allowed_files_json, "
            "worktree, depends_on_json, red_test, verification_json, "
            "invariants, resource_note, state, created_at, updated_at, "
            "worktree_identity, tool_use_id) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, 'medium', ?, ?, ?, 'test_x', "
            "'[]', 'inv', ?, ?, ?, ?, ?, ?)",
            (
                packet_id,
                issue_id,
                project_key,
                cell_id,
                session_id,
                model_tier,
                json.dumps(allowed_files or ["src/a.py"]),
                stored_worktree,
                # INFRA-280: kept populated for historical-readability
                # realism only -- ``build_graph`` derives packet
                # prerequisites from ``work_edges`` (written below),
                # never from this column.
                json.dumps(depends_on or []),
                resource_note,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
                worktree_identity,
                tool_use_id,
            ),
        )
        # INFRA-280: the durable prerequisite representation
        # ``build_graph`` actually reads.
        for dependency_id in depends_on or []:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'prerequisite', ?)",
                (
                    packet_node_id(dependency_id),
                    packet_node_id(packet_id),
                    project_key,
                    NOW.isoformat(),
                ),
            )


def seed_lease(
    database: Database,
    issue_id: str,
    *,
    project_key: str = PROJECT,
    state: str = "leased",
    worktree_identity: str | None = AUTO_IDENTITY,
) -> None:
    """A lease at the fixed path ``/repo/lane``; ``worktree_identity`` as
    for :func:`seed_packet` (``None`` seeds a pre-correction row)."""

    if worktree_identity == AUTO_IDENTITY:
        worktree_identity = text_worktree_identity("/repo/lane")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at, worktree_identity) "
            "VALUES (?, ?, ?, '/repo', '/repo/lane', 'feature/x', "
            "'origin', ?, ?, ?, ?)",
            (
                f"lease-{issue_id}",
                project_key,
                issue_id,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
                worktree_identity,
            ),
        )


def seed_cell(
    database: Database,
    *,
    cell_id: str = "cell-1",
    project_key: str = PROJECT,
    session_id: str = "session-1",
    state: str = "active",
) -> None:
    """An ACTIVE ``project_cells`` row bound to ``session_id``.

    INFRA-359: ``execution_occupancy.active_workers`` counts a
    ``subagent_packets`` reservation only for a cell it can find here
    -- a packet seeded for a ``cell_id``/``session_id`` pair with no
    matching active cell row is invisible to worker capacity by
    design (an orphaned packet names no live session to attribute a
    worker to).
    """

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "session_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (cell_id, project_key, state, session_id, NOW.isoformat(), NOW.isoformat()),
        )


def seed_roadmap_node_raw(
    database: Database,
    node_id: str,
    *,
    claims: list[str],
    title: str = "raw roadmap node",
    issue_id: str | None = None,
    state: str = "planned",
    project_key: str = PROJECT,
) -> None:
    """Insert a ``work_nodes`` row directly, bypassing
    ``WorkGraphStore.upsert_node`` -- the write-time resolver there
    (``resolve_all_for_write`` + ``dict.fromkeys``, INFRA-371
    correction db630835) already resolves and dedupes ``claims_json``
    before it is ever stored, so this is the only way to seed a
    PRE-CORRECTION-shaped row: raw, unresolved claim aliases -- some of
    which may resolve to the SAME typed identity only once
    ``build_graph`` reads and resolves them -- exactly like a row
    written before that correction existed."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_nodes("
            "node_id, schema_version, project_key, kind, issue_id, "
            "title, deliverable, authorized, optional, state, "
            "owner_role, claims_json, parked_reason, created_at, "
            "updated_at) "
            "VALUES (?, 1, ?, 'roadmap', ?, ?, NULL, 1, 0, ?, NULL, ?, "
            "NULL, ?, ?)",
            (
                node_id,
                project_key,
                issue_id,
                title,
                state,
                json.dumps(claims),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


class TestPacketConflicts:
    def test_independent_packet_is_eligible_alongside_a_running_one(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "running-packet",
            issue_id="INFRA-1",
            state="reserved",
            allowed_files=["src/running.py"],
        )
        seed_packet(
            database,
            "free-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/free.py"],
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        free_id = packet_node_id("free-packet")
        assert free_id in graph.eligible
        node = next(n for n in graph.nodes if n.node_id == free_id)
        assert node.state == "ready"
        assert node.dispatch_eligible is True
        assert node.parked_reason is None

    def test_file_conflict_allows_isolated_worktrees(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "running-packet",
            issue_id="INFRA-1",
            state="reserved",
            allowed_files=["src/shared.py"],
        )
        seed_packet(
            database,
            "conflicting-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/shared.py"],
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        conflict_id = packet_node_id("conflicting-packet")
        assert conflict_id in graph.ready
        assert conflict_id in graph.eligible
        node = next(n for n in graph.nodes if n.node_id == conflict_id)
        assert node.parked_reason is None

    def test_worktree_conflict_blocks_eligibility_but_not_readiness(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "running-packet",
            issue_id="INFRA-1",
            state="reserved",
            allowed_files=["src/one.py"],
            worktree="/tmp/shared-lane",
        )
        seed_packet(
            database,
            "conflicting-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/two.py"],
            worktree="/tmp/shared-lane",
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        conflict_id = packet_node_id("conflicting-packet")
        assert conflict_id in graph.ready
        assert conflict_id not in graph.eligible
        node = next(n for n in graph.nodes if n.node_id == conflict_id)
        assert node.parked_reason == (
            "worktree conflict with running packet running-"
        )

    def test_child_slots_exhausted_empties_eligible(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_cell(database)
        for index in range(MAX_ACTIVE_CHILDREN):
            seed_packet(
                database,
                f"reserved-{index}",
                issue_id="INFRA-1",
                state="reserved",
                allowed_files=[f"src/reserved_{index}.py"],
            )
        seed_packet(
            database,
            "waiting-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/waiting.py"],
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        assert graph.eligible == ()
        waiting_id = packet_node_id("waiting-packet")
        node = next(n for n in graph.nodes if n.node_id == waiting_id)
        assert node.state == "ready"
        assert node.parked_reason == (
            f"child slots exhausted "
            f"({MAX_ACTIVE_CHILDREN}/{MAX_ACTIVE_CHILDREN})"
        )


def seed_started_execution(
    database: Database,
    *,
    session_id: str = "session-1",
    child_id: str,
    tool_use_id: str,
) -> None:
    """A ``started`` ``lead_children`` execution -- the durable fact
    ``build_graph``'s ``adopting_packet`` proof (INFRA-359, correction
    138928fb P4/8.5) looks for."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, "
            "state, started_at, completed_at, tool_use_id) VALUES "
            "(?, ?, 1, 'started', ?, NULL, ?)",
            (session_id, child_id, NOW.isoformat(), tool_use_id),
        )


class TestAdoptingPacketCapacityExemption:
    """INFRA-359 (correction 138928fb, P4/8.5): ``build_graph``'s
    ``adopting_packet`` kwarg exempts ONE proven packet node from the
    capacity park -- never any other node, and never the graph's own
    reported ``active_worker_count``."""

    def test_adopting_packet_exempts_only_the_named_node_at_the_cap(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_cell(database)
        for index in range(MAX_ACTIVE_CHILDREN - 1):
            seed_packet(
                database,
                f"reserved-{index}",
                issue_id="INFRA-1",
                state="reserved",
                allowed_files=[f"src/reserved_{index}.py"],
            )
        seed_started_execution(
            database, child_id="live-child", tool_use_id="live-tool-use"
        )
        seed_packet(
            database,
            "adopting-target",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/adopting-target.py"],
        )
        seed_packet(
            database,
            "second-eligible",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/second-eligible.py"],
        )

        graph = build_graph(
            database,
            PROJECT,
            now=NOW,
            slot_limit=MAX_ACTIVE_CHILDREN,
            adopting_packet=("adopting-target", "live-tool-use"),
        )

        assert graph.active_worker_count == MAX_ACTIVE_CHILDREN
        target_id = packet_node_id("adopting-target")
        target_node = next(n for n in graph.nodes if n.node_id == target_id)
        assert target_node.dispatch_eligible is True
        assert target_node.parked_reason is None

        # A SECOND eligible packet (not the one named by
        # ``adopting_packet``) stays parked at the full, unadjusted
        # count -- the exemption never spreads beyond the one proven
        # node.
        second_id = packet_node_id("second-eligible")
        second_node = next(n for n in graph.nodes if n.node_id == second_id)
        assert second_node.dispatch_eligible is False
        assert second_node.parked_reason == (
            f"child slots exhausted "
            f"({MAX_ACTIVE_CHILDREN}/{MAX_ACTIVE_CHILDREN})"
        )

    def test_no_adopting_packet_parks_both_at_the_cap(
        self, database: Database
    ) -> None:
        """An initial reservation (``adopting_packet=None``, the
        default) proves and exempts nothing -- even a packet whose
        ``tool_use_id`` WOULD match a live execution if named stays
        parked exactly like any other packet at the cap."""

        seed_issue(database, "INFRA-1", state="in_development")
        seed_cell(database)
        for index in range(MAX_ACTIVE_CHILDREN - 1):
            seed_packet(
                database,
                f"reserved-{index}",
                issue_id="INFRA-1",
                state="reserved",
                allowed_files=[f"src/reserved_{index}.py"],
            )
        seed_started_execution(
            database, child_id="live-child", tool_use_id="live-tool-use"
        )
        seed_packet(
            database,
            "adopting-target",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/adopting-target.py"],
        )
        seed_packet(
            database,
            "second-eligible",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/second-eligible.py"],
        )

        graph = build_graph(
            database, PROJECT, now=NOW, slot_limit=MAX_ACTIVE_CHILDREN
        )

        assert graph.active_worker_count == MAX_ACTIVE_CHILDREN
        for node_id in (
            packet_node_id("adopting-target"),
            packet_node_id("second-eligible"),
        ):
            node = next(n for n in graph.nodes if n.node_id == node_id)
            assert node.dispatch_eligible is False
            assert node.parked_reason == (
                f"child slots exhausted "
                f"({MAX_ACTIVE_CHILDREN}/{MAX_ACTIVE_CHILDREN})"
            )

    def test_adopting_packet_with_no_matching_started_execution_exempts_nothing(
        self, database: Database
    ) -> None:
        """``adopting_packet`` names a packet, but the ``tool_use_id``
        has no ``started`` execution bound to it in an active session
        of the project -- the proof fails, so the named node is parked
        exactly like an ordinary reservation attempt at the cap."""

        seed_issue(database, "INFRA-1", state="in_development")
        seed_cell(database)
        for index in range(MAX_ACTIVE_CHILDREN):
            seed_packet(
                database,
                f"reserved-{index}",
                issue_id="INFRA-1",
                state="reserved",
                allowed_files=[f"src/reserved_{index}.py"],
            )
        seed_packet(
            database,
            "adopting-target",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/adopting-target.py"],
        )

        graph = build_graph(
            database,
            PROJECT,
            now=NOW,
            slot_limit=MAX_ACTIVE_CHILDREN,
            adopting_packet=("adopting-target", "never-started-tool-use"),
        )

        assert graph.active_worker_count == MAX_ACTIVE_CHILDREN
        target_id = packet_node_id("adopting-target")
        target_node = next(n for n in graph.nodes if n.node_id == target_id)
        assert target_node.dispatch_eligible is False
        assert target_node.parked_reason == (
            f"child slots exhausted "
            f"({MAX_ACTIVE_CHILDREN}/{MAX_ACTIVE_CHILDREN})"
        )


class TestReturnedPacketClaimHold:
    """Sol correction (INFRA-338 packet 1): a packet holds its file and
    worktree claims while ``reserved`` AND ``returned`` -- it releases
    them only in ``accepted``, ``failed``, or ``rejected``. A returned
    packet is NOT "running" for ``MAX_ACTIVE_CHILDREN`` slot-counting
    purposes (that stays reserved-only), but it still blocks another
    packet's admission over the same file or worktree exactly like a
    reserved one does."""

    def test_a_returned_packet_allows_file_overlap_in_another_worktree(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "returned-packet",
            issue_id="INFRA-1",
            state="returned",
            allowed_files=["src/shared.py"],
        )
        seed_packet(
            database,
            "conflicting-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/shared.py"],
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        conflict_id = packet_node_id("conflicting-packet")
        assert conflict_id in graph.eligible
        node = next(n for n in graph.nodes if n.node_id == conflict_id)
        assert node.parked_reason is None

    def test_a_returned_packet_still_blocks_a_worktree_conflict(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "returned-packet",
            issue_id="INFRA-1",
            state="returned",
            allowed_files=["src/one.py"],
            worktree="/tmp/shared-lane",
        )
        seed_packet(
            database,
            "conflicting-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/two.py"],
            worktree="/tmp/shared-lane",
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        conflict_id = packet_node_id("conflicting-packet")
        assert conflict_id not in graph.eligible
        node = next(n for n in graph.nodes if n.node_id == conflict_id)
        assert node.parked_reason == (
            "worktree conflict with running packet returned"
        )

    def test_a_returned_packet_does_not_consume_a_child_slot(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_cell(database)
        for index in range(MAX_ACTIVE_CHILDREN):
            seed_packet(
                database,
                f"reserved-{index}",
                issue_id="INFRA-1",
                state="reserved",
                allowed_files=[f"src/reserved_{index}.py"],
            )
        seed_packet(
            database,
            "returned-packet",
            issue_id="INFRA-1",
            state="returned",
            allowed_files=["src/returned.py"],
        )
        seed_packet(
            database,
            "waiting-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/waiting.py"],
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        # Child slots are already exhausted by the ``reserved`` packets
        # alone (MAX_ACTIVE_CHILDREN of them) -- the returned packet is
        # NOT counted in that number, so the parked reason still reads
        # the reserved-only count, not one higher.
        waiting_id = packet_node_id("waiting-packet")
        node = next(n for n in graph.nodes if n.node_id == waiting_id)
        assert node.parked_reason == (
            f"child slots exhausted "
            f"({MAX_ACTIVE_CHILDREN}/{MAX_ACTIVE_CHILDREN})"
        )
        assert packet_node_id("returned-packet") not in graph.running

    @pytest.mark.parametrize("release_state", ["accepted", "failed", "rejected"])
    def test_settling_the_returned_packet_releases_its_claim(
        self, database: Database, release_state: str
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "returned-packet",
            issue_id="INFRA-1",
            state="returned",
            allowed_files=["src/shared.py"],
            worktree="/shared-checkout",
        )
        seed_packet(
            database,
            "waiting-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/shared.py"],
            worktree="/shared-checkout",
        )

        blocked = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        waiting_id = packet_node_id("waiting-packet")
        assert waiting_id not in blocked.eligible

        with database.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET state = ? WHERE packet_id = ?",
                (release_state, "returned-packet"),
            )

        released = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(n for n in released.nodes if n.node_id == waiting_id)
        assert waiting_id in released.eligible
        assert node.parked_reason is None


class TestUnifiedClaimVocabulary:
    """Sol correction (INFRA-338 packet 2): a packet's claims and a
    roadmap/issue node's claims compare in the SAME ``file:``/
    ``worktree:`` vocabulary, so a RUNNING (reserved or returned)
    packet can now park an overlapping roadmap/issue node, not only
    the reverse."""

    def test_a_reserved_packet_blocks_an_overlapping_bound_roadmap_alias(
        self, database: Database
    ) -> None:
        # INFRA-371 correction 34c0d70b (packet 4): planned while the alias
        # first-binds (a reserved packet refuses that bind typed), then
        # moved to ``reserved`` so build_graph sees the claim holder.
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "reserved-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/shared.py"],
            worktree="/shared-checkout",
        )
        seed_issue(database, "INFRA-2", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_node(
            node_id="roadmap:blocked-alias",
            project_key=PROJECT,
            title="blocked alias",
            issue_id="INFRA-2",
            claims=("worktree:/shared-checkout",),
        )
        bind_node(
            database,
            node_id="roadmap:blocked-alias",
            execution_node=issue_node_id("INFRA-2"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET state='reserved' WHERE packet_id=?",
                ("reserved-packet",),
            )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(n for n in graph.nodes if n.node_id == "roadmap:blocked-alias")
        assert node.dispatch_eligible is False
        assert node.parked_reason == (
            "worktree conflict with running packet reserved"
        )

    def test_a_reserved_packet_blocks_an_overlapping_unbound_issue_worktree(
        self, database: Database
    ) -> None:
        """The reverse direction already worked before this
        correction (an issue's own ``worktree:`` claim, from a live
        lease, could already conflict with a packet); this proves the
        packet's ``file:``-vocabulary claim is now visible to a
        roadmap alias sharing the SAME worktree claim too."""

        seed_issue(database, "INFRA-1", state="in_development")
        # INFRA-371 correction 34c0d70b (packet 4): planned while the alias
        # first-binds (a reserved packet refuses that bind typed), then
        # moved to ``reserved`` so build_graph sees the claim holder.
        seed_packet(
            database,
            "reserved-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/one.py"],
            worktree="/tmp/shared-lane",
        )
        seed_issue(database, "INFRA-2", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_node(
            node_id="roadmap:blocked-alias",
            project_key=PROJECT,
            title="blocked alias",
            issue_id="INFRA-2",
            claims=("worktree:/tmp/shared-lane",),
        )
        bind_node(
            database,
            node_id="roadmap:blocked-alias",
            execution_node=issue_node_id("INFRA-2"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET state='reserved' WHERE packet_id=?",
                ("reserved-packet",),
            )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(n for n in graph.nodes if n.node_id == "roadmap:blocked-alias")
        assert node.dispatch_eligible is False
        assert node.parked_reason == "worktree conflict with running packet reserved"

    def test_a_reserved_packet_blocks_a_bound_roadmap_alias_of_its_OWN_issue(
        self, database: Database
    ) -> None:
        """INFRA-371 follow-up correction: ``_find_claim_conflict``'s
        same-issue-packet exemption is removed -- a child packet
        holding an EXCLUSIVE worktree its OWN parent issue's roadmap
        alias also declares must refuse exactly like a foreign-issue
        packet does. This is the roadmap-alias reachability path the
        correction named."""

        seed_issue(database, "INFRA-9101", state="queued")
        # INFRA-371 correction 34c0d70b (packet 4): planned while the alias
        # first-binds (a reserved packet refuses that bind typed), then
        # moved to ``reserved`` so build_graph sees the claim holder.
        seed_packet(
            database,
            "same-issue-reserved-packet",
            issue_id="INFRA-9101",
            state="planned",
            allowed_files=["src/own.py"],
            worktree="/tmp/own-issue-lane",
        )
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_node(
            node_id="roadmap:own-issue-alias",
            project_key=PROJECT,
            title="own issue alias",
            issue_id="INFRA-9101",
            claims=("worktree:/tmp/own-issue-lane",),
        )
        bind_node(
            database,
            node_id="roadmap:own-issue-alias",
            execution_node=issue_node_id("INFRA-9101"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET state='reserved' WHERE packet_id=?",
                ("same-issue-reserved-packet",),
            )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(n for n in graph.nodes if n.node_id == "roadmap:own-issue-alias")
        assert node.dispatch_eligible is False
        assert node.parked_reason == "worktree conflict with running packet same-iss"

    def test_a_reserved_packet_blocks_its_OWN_issues_live_lease_mirrored_alias(
        self, database: Database
    ) -> None:
        """Mirror direction: the parent issue's EXCLUSIVE claim comes
        from a REAL ``worktree_leases`` row (not a hand-declared
        roadmap claim) -- the roadmap alias inherits it through the
        UNCONDITIONAL claim-combination step (``build_graph``'s
        binding-group section unions the executor issue's own claims
        onto every bound alias regardless of occupying state), so a
        same-issue packet already reserved at that exact lease path
        (aliased here as a dot-segment spelling) still refuses the
        alias -- reachable even though the packet grabbed the worktree
        before the parent's own lease-derived claim existed on the
        alias's declared scope."""

        seed_issue(database, "INFRA-9102", state="queued")
        seed_lease(database, "INFRA-9102")  # fixed at "/repo/lane"
        seed_packet(
            database,
            "same-issue-lease-packet",
            issue_id="INFRA-9102",
            state="reserved",
            allowed_files=["src/lease.py"],
            # A dot-segment alias of the lease path: under INFRA-371
            # correction db630835 the alias and the lease share ONE
            # stored typed identity, established at the write boundary
            # -- the raw path text never enters comparison.
            worktree="/repo/lane/.",
            worktree_identity=text_worktree_identity("/repo/lane"),
        )
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_node(
            node_id="roadmap:own-issue-lease-alias",
            project_key=PROJECT,
            title="own issue lease alias",
            issue_id="INFRA-9102",
            claims=(),
        )
        bind_node(
            database,
            node_id="roadmap:own-issue-lease-alias",
            execution_node=issue_node_id("INFRA-9102"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )

        # ``activating_issue`` (INFRA-336 finding 1): the lease already
        # composed for INFRA-9102's own in-flight activation must not
        # itself park the issue "already leased" -- exactly like the
        # real ``_activate_issue_body`` re-check does -- so the
        # alias's OWN worktree-conflict reason (against the packet)
        # surfaces instead of being masked by that unrelated park.
        graph = build_graph(
            database,
            PROJECT,
            now=NOW,
            slot_limit=6,
            activating_issue="INFRA-9102",
        )

        node = next(
            n for n in graph.nodes if n.node_id == "roadmap:own-issue-lease-alias"
        )
        assert node.dispatch_eligible is False
        assert "worktree conflict with running packet" in (node.parked_reason or "")


class TestClaimResolutionOrderStability:
    """Sol correction 18656c91: ``build_graph`` resolves a roadmap
    node's raw ``claims_json`` aliases through
    ``WorktreeClaimResolver`` (INFRA-371 correction db630835) and must
    dedupe the result with STABLE first-seen order -- ``dict.fromkeys``
    after resolution, never ``sorted(set(...))``. The latter both drops
    a later duplicate of an equivalent resolved identity (correct) AND
    silently replaces the authored/first-occurrence order of every
    OTHER claim with lexical order (the regression) -- exactly the
    shape ``tests/test_cli.py::
    test_work_graph_import_populates_the_committed_roadmap`` catches
    against the checked-in roadmap document.

    Correction 97071647 (P2): ``WorktreeClaimResolver.resolve`` (the
    READ side ``build_graph`` uses here) no longer resolves a raw,
    still-unconverted ``worktree:<path>`` entry against whichever
    lease/packet rows happen to be LIVE right now -- that dynamic
    lookup is exactly what let an unchanged stored claim retarget
    across two different physical checkouts as leases churned. Every
    unconverted raw claim on ONE row resolves to that row's own stable
    ``wt:legacy:<node_id>`` instead, so two DIFFERENT raw path aliases
    on the SAME node now collapse into the identical fallback value --
    the dedup/ordering proof below is unchanged in shape, only in which
    mechanism produces the collision."""

    def test_duplicate_resolved_identities_dedupe_in_first_seen_order(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-9300", state="queued")
        seed_lease(database, "INFRA-9300")  # stored path "/repo/lane"

        # Two raw, UNCONVERTED path aliases -- different text, neither
        # ever durably rewritten -- both collapse to this node's own
        # ``wt:legacy:`` fallback, interleaved with a distinct,
        # never-duplicated file claim.
        seed_roadmap_node_raw(
            database,
            "roadmap:dup-alias",
            claims=[
                "file:src/z_first.py",
                "worktree:/repo/lane",
                "file:src/a_second.py",
                "worktree:/repo/another-lane",
            ],
        )
        expected = (
            "file:src/z_first.py",
            "wt:legacy:roadmap:dup-alias",
            "file:src/a_second.py",
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(n for n in graph.nodes if n.node_id == "roadmap:dup-alias")
        assert node.claims == expected

        # Same proof again after a genuine close/open restart: nothing
        # about the durable ``claims_json`` row changes on a read, so a
        # freshly opened connection resolves the same raw aliases to
        # the same deduped, first-occurrence-ordered result.
        db_path = database.path
        database.close()
        reopened = Database.open(db_path)
        try:
            restarted_graph = build_graph(reopened, PROJECT, now=NOW, slot_limit=6)
        finally:
            reopened.close()
        restarted_node = next(
            n for n in restarted_graph.nodes if n.node_id == "roadmap:dup-alias"
        )
        assert restarted_node.claims == expected

    def test_unconverted_raw_claim_never_retargets_as_live_evidence_churns(
        self, database: Database
    ) -> None:
        """Correction 97071647 (P2): a raw, still-unconverted
        ``worktree:<path>`` claim resolves to the SAME stable
        ``wt:legacy:<node_id>`` value before and after the lease that
        once sat at that exact path is reclaimed and a DIFFERENT lease
        registers at the identical path text under a different
        identity -- ``build_graph`` never dynamically re-resolves an
        unchanged raw claim from whichever rows happen to be live now.
        """

        seed_issue(database, "INFRA-9301", state="queued")
        seed_lease(database, "INFRA-9301")  # stored path "/repo/lane"
        seed_roadmap_node_raw(
            database,
            "roadmap:churn-alias",
            claims=["worktree:/repo/lane"],
        )
        expected = ("wt:legacy:roadmap:churn-alias",)

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(n for n in graph.nodes if n.node_id == "roadmap:churn-alias")
        assert node.claims == expected

        with database.transaction() as connection:
            connection.execute(
                "UPDATE worktree_leases SET state = 'reclaimed' "
                "WHERE issue_id = 'INFRA-9301'"
            )
        seed_issue(database, "INFRA-9302", state="queued")
        seed_lease(
            database,
            "INFRA-9302",  # stored path "/repo/lane" too -- reused text
            worktree_identity=format_phys_worktree_identity(
                "f" * 32
            ),  # deliberately DIFFERENT from INFRA-9301's own identity
        )

        graph_after_churn = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node_after_churn = next(
            n for n in graph_after_churn.nodes if n.node_id == "roadmap:churn-alias"
        )
        assert node_after_churn.claims == expected


class TestBindingGroupOrderStability:
    """Correction 1b5bd510 (P3) required test: ``build_graph``'s combined
    claim sequence for two live leases on one issue, and for two
    roadmap aliases bound to that issue as their shared executor, is
    driven ENTIRELY by each row's own durable ordering key
    (``acquired_at``/``created_at``, then a unique tie-break) --
    correction 97071647 (P4)'s fix -- never by ``lease_id``/``node_id``
    lexical order and never by SQLite's own unordered-scan direction.
    Every id below is deliberately chosen so the LEXICAL order is the
    exact REVERSE of the durable-timestamp order, so a regression to
    lexical (or unordered) sorting would silently flip the pinned
    sequence."""

    def test_two_leases_and_two_bound_aliases_produce_a_pinned_claim_sequence(
        self, database: Database
    ) -> None:
        issue_id = "INFRA-9610"
        seed_issue(database, issue_id, state="in_development")

        # Two live leases for the SAME issue. ``lease-alpha`` sorts
        # FIRST lexically but is acquired SECOND; ``lease-charlie``
        # sorts LAST lexically but is acquired FIRST. Only the
        # acquired_at-first ordering produces the expected sequence.
        charlie_identity = format_phys_worktree_identity("c" * 32)
        alpha_identity = format_phys_worktree_identity("a" * 32)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO worktree_leases(lease_id, project_key, "
                "issue_id, repo_path, path, branch, remote, state, "
                "acquired_at, updated_at, worktree_identity) VALUES "
                "(?, ?, ?, '/repo', '/repo/lane-charlie', 'feature/x', "
                "'origin', 'leased', ?, ?, ?)",
                (
                    "lease-charlie",
                    PROJECT,
                    issue_id,
                    NOW.isoformat(),
                    NOW.isoformat(),
                    charlie_identity,
                ),
            )
            connection.execute(
                "INSERT INTO worktree_leases(lease_id, project_key, "
                "issue_id, repo_path, path, branch, remote, state, "
                "acquired_at, updated_at, worktree_identity) VALUES "
                "(?, ?, ?, '/repo', '/repo/lane-alpha', 'feature/x', "
                "'origin', 'leased', ?, ?, ?)",
                (
                    "lease-alpha",
                    PROJECT,
                    issue_id,
                    (NOW + timedelta(seconds=1)).isoformat(),
                    (NOW + timedelta(seconds=1)).isoformat(),
                    alpha_identity,
                ),
            )

        # Two roadmap aliases bound to the issue as their executor.
        # ``roadmap:bravo-alias`` sorts FIRST lexically but is created
        # SECOND; ``roadmap:yankee-alias`` sorts LAST lexically but is
        # created FIRST. Non-lexical, distinct, never-duplicated claims
        # on each, plus a distinct committed (bound) claim snapshot.
        yankee_committed = format_phys_worktree_identity("1" * 32)
        bravo_committed = format_phys_worktree_identity("2" * 32)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_nodes(node_id, schema_version, "
                "project_key, kind, issue_id, title, deliverable, "
                "authorized, optional, state, owner_role, claims_json, "
                "parked_reason, created_at, updated_at) VALUES "
                "(?, 1, ?, 'roadmap', NULL, ?, NULL, 1, 0, 'running', "
                "NULL, ?, NULL, ?, ?)",
                (
                    "roadmap:yankee-alias",
                    PROJECT,
                    "roadmap:yankee-alias",
                    json.dumps(["file:src/z_alpha.py", "file:src/a_alpha.py"]),
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO work_node_bindings(node_id, execution_node, "
                "completion_json, revision, updated_at, scope_hash, "
                "claims_json) VALUES (?, ?, ?, 1, ?, 'placeholder', ?)",
                (
                    "roadmap:yankee-alias",
                    issue_node_id(issue_id),
                    json.dumps({"kind": "manual"}),
                    NOW.isoformat(),
                    json.dumps([yankee_committed]),
                ),
            )
            connection.execute(
                "INSERT INTO work_nodes(node_id, schema_version, "
                "project_key, kind, issue_id, title, deliverable, "
                "authorized, optional, state, owner_role, claims_json, "
                "parked_reason, created_at, updated_at) VALUES "
                "(?, 1, ?, 'roadmap', NULL, ?, NULL, 1, 0, 'running', "
                "NULL, ?, NULL, ?, ?)",
                (
                    "roadmap:bravo-alias",
                    PROJECT,
                    "roadmap:bravo-alias",
                    json.dumps(["file:src/q_bravo.py"]),
                    (NOW + timedelta(seconds=1)).isoformat(),
                    (NOW + timedelta(seconds=1)).isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO work_node_bindings(node_id, execution_node, "
                "completion_json, revision, updated_at, scope_hash, "
                "claims_json) VALUES (?, ?, ?, 1, ?, 'placeholder', ?)",
                (
                    "roadmap:bravo-alias",
                    issue_node_id(issue_id),
                    json.dumps({"kind": "manual"}),
                    (NOW + timedelta(seconds=1)).isoformat(),
                    json.dumps([bravo_committed]),
                ),
            )

        expected = (
            format_issue_worktree_identity(issue_id),
            charlie_identity,
            alpha_identity,
            "file:src/z_alpha.py",
            "file:src/a_alpha.py",
            yankee_committed,
            "file:src/q_bravo.py",
            bravo_committed,
        )

        def snapshot(db: Database) -> tuple[str, ...]:
            graph = build_graph(db, PROJECT, now=NOW, slot_limit=6)
            by_id = {node.node_id: node.claims for node in graph.nodes}
            # The issue and both bound aliases all mirror the identical
            # combined sequence.
            assert by_id[issue_node_id(issue_id)] == by_id["roadmap:yankee-alias"]
            assert by_id[issue_node_id(issue_id)] == by_id["roadmap:bravo-alias"]
            return by_id[issue_node_id(issue_id)]

        assert snapshot(database) == expected

        # Byte-identical under both directions of SQLite's own
        # unordered-scan pragma -- the explicit ORDER BY, not scan
        # direction, must be what determines this sequence.
        database.execute("PRAGMA reverse_unordered_selects = ON")
        assert snapshot(database) == expected
        database.execute("PRAGMA reverse_unordered_selects = OFF")
        assert snapshot(database) == expected

        # Byte-identical after a full close/reopen too.
        db_path = Path(
            database._connection.execute("PRAGMA database_list").fetchone()["file"]
        )
        database.close()
        reopened = Database.open(db_path)
        try:
            assert snapshot(reopened) == expected
        finally:
            reopened.close()


class TestDependencyRelease:
    def test_successor_waits_then_releases_once_dependency_is_accepted(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "dependency-packet",
            issue_id="INFRA-1",
            state="reserved",
            allowed_files=["src/dep.py"],
        )
        seed_packet(
            database,
            "successor-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/successor.py"],
            depends_on=["dependency-packet"],
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        successor_id = packet_node_id("successor-packet")
        node = next(n for n in graph.nodes if n.node_id == successor_id)
        assert node.dependency_ready is False
        assert successor_id not in graph.ready
        assert successor_id not in graph.eligible
        assert node.parked_reason == "waiting on packet:dependency-packet"

        with database.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET state = 'accepted' "
                "WHERE packet_id = 'dependency-packet'",
            )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(n for n in graph.nodes if n.node_id == successor_id)
        assert node.dependency_ready is True
        assert node.state == "ready"
        assert successor_id in graph.ready
        assert successor_id in graph.eligible
        assert node.parked_reason is None

    def test_packet_dependencies_are_read_from_work_edges_never_depends_on_json(
        self, database: Database
    ) -> None:
        """INFRA-280: ``build_graph`` derives a packet's prerequisite
        edges from ``work_edges`` only -- a stale/mismatched
        ``depends_on_json`` (what a hand-rolled or pre-108 row might
        still carry) is never consulted, and the derivation is never a
        persisted flag on the row itself."""

        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "dependency-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/dep.py"],
        )
        # ``depends_on_json`` deliberately carries no dependency at all
        # (unlike the real prerequisite, which is written straight to
        # ``work_edges`` below) -- proving the column is never read.
        seed_packet(
            database,
            "successor-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/successor.py"],
            depends_on=[],
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'prerequisite', ?)",
                (
                    packet_node_id("dependency-packet"),
                    packet_node_id("successor-packet"),
                    PROJECT,
                    NOW.isoformat(),
                ),
            )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        successor_id = packet_node_id("successor-packet")
        node = next(n for n in graph.nodes if n.node_id == successor_id)
        assert node.dependency_ready is False
        assert node.parked_reason == "waiting on packet:dependency-packet"
        assert node.prerequisites == (packet_node_id("dependency-packet"),)


class TestPacketParentEdges:
    """INFRA-349 (vertical A): a packet's graph-visible parent is a
    ``kind='parent'`` ``work_edges`` row (packet -> its own parent
    issue), disjoint from the ``kind='prerequisite'`` edges the same
    table already carries. ``build_graph`` must surface it as
    ``WorkNode.parent_node_id`` while never letting it leak into
    prerequisites, readiness, cycle detection, or the public ``edges``
    tuple."""

    def _seed_parent_edge(
        self, database: Database, *, packet_id: str, issue_id: str
    ) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (
                    packet_node_id(packet_id),
                    issue_node_id(issue_id),
                    PROJECT,
                    NOW.isoformat(),
                ),
            )

    def test_parent_edge_surfaces_as_parent_node_id_excluded_from_prerequisites(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "dependency-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/dep.py"],
        )
        seed_packet(
            database,
            "packet-a",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/a.py"],
            depends_on=["dependency-packet"],
        )
        self._seed_parent_edge(
            database, packet_id="packet-a", issue_id="INFRA-1"
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        packet_id = packet_node_id("packet-a")
        node = next(n for n in graph.nodes if n.node_id == packet_id)
        assert node.parent_node_id == issue_node_id("INFRA-1")
        # Only the real prerequisite edge shows up here -- the parent
        # edge (same table, different ``kind``) is never mixed in.
        assert node.prerequisites == (packet_node_id("dependency-packet"),)

        # A node with no ``kind='parent'`` row of its own (the issue,
        # and the dependency packet) reports ``None``, never inferring
        # one from ``issue_id`` alone.
        issue_node = next(
            n for n in graph.nodes if n.node_id == issue_node_id("INFRA-1")
        )
        assert issue_node.parent_node_id is None
        dependency_node = next(
            n for n in graph.nodes if n.node_id == packet_node_id("dependency-packet")
        )
        assert dependency_node.parent_node_id is None

        # The public edges tuple stays prerequisite-only.
        assert (packet_id, issue_node_id("INFRA-1")) not in {
            (edge.from_node, edge.to_node) for edge in graph.edges
        }

    def test_parent_edge_never_gates_readiness_or_produces_a_prerequisite_reason(
        self, database: Database
    ) -> None:
        """A planned packet whose parent issue is not yet in
        development is parked via the existing, ``issue_id``-driven
        "waiting for parent issue ... activation" rule
        (``tests/test_parent_child_activation.py``), NOT via any
        ``work_edges`` prerequisite derived from the parent edge -- the
        reason text must stay exactly what it was before this edge
        existed, and no "waiting on issue:..." prerequisite-style
        reason must ever appear."""

        seed_issue(database, "INFRA-1", state="queued")
        seed_packet(
            database,
            "packet-a",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/a.py"],
        )
        self._seed_parent_edge(
            database, packet_id="packet-a", issue_id="INFRA-1"
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(
            n for n in graph.nodes if n.node_id == packet_node_id("packet-a")
        )
        assert node.parent_node_id == issue_node_id("INFRA-1")
        # No prerequisite was ever derived from the parent edge --
        # dependency readiness (vacuously true with zero prerequisites)
        # is untouched by it.
        assert node.prerequisites == ()
        assert node.dependency_ready is True
        assert node.dispatch_eligible is False
        assert node.parked_reason == (
            "waiting for parent issue INFRA-1 activation (currently queued)"
        )
        assert "waiting on issue:INFRA-1" not in (node.parked_reason or "")

    def test_parent_and_prerequisite_edges_coexist_for_the_identical_endpoint_pair(
        self, database: Database
    ) -> None:
        """Sol correction 518079a3 (INFRA-349 packet 2): a prior version
        of this test used the OPPOSITE edge direction for the
        ``kind='parent'`` and ``kind='prerequisite'`` rows (parent
        packet->issue, prerequisite issue->packet), which never actually
        exercises ``work_edges``'s key -- those are two different
        ``(from_node, to_node)`` pairs even though they name the same
        two nodes. This version seeds BOTH kinds on the EXACT SAME
        ``(from_node, to_node)`` pair (``packet:packet-a ->
        issue:INFRA-1``) -- the collision migration 0110's
        ``PRIMARY KEY (from_node, to_node, kind)`` exists to make safe.
        Under the pre-0110 key, the second insert would have overwritten
        the first (or, backfilled via ``INSERT OR IGNORE``, would have
        been silently dropped); here both rows must durably coexist, and
        neither the parent fact nor the prerequisite fact may be
        overwritten, suppressed, or reinterpreted as the other."""

        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "packet-a",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/a.py"],
        )
        self._seed_parent_edge(
            database, packet_id="packet-a", issue_id="INFRA-1"
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'prerequisite', ?)",
                (
                    packet_node_id("packet-a"),
                    issue_node_id("INFRA-1"),
                    PROJECT,
                    NOW.isoformat(),
                ),
            )

        # Both rows are durably present, under the identical endpoint
        # pair, each keeping its own kind -- neither insert touched the
        # other's row.
        rows = database.execute(
            "SELECT kind FROM work_edges WHERE from_node = ? AND to_node = ? "
            "ORDER BY kind",
            (packet_node_id("packet-a"), issue_node_id("INFRA-1")),
        ).fetchall()
        assert [str(row["kind"]) for row in rows] == ["parent", "prerequisite"]

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        assert graph.cycles == ()
        packet_node = next(
            n for n in graph.nodes if n.node_id == packet_node_id("packet-a")
        )
        # The parent fact is untouched by the sibling prerequisite row
        # sharing its exact endpoints.
        assert packet_node.parent_node_id == issue_node_id("INFRA-1")
        # packet-a is the PREREQUISITE side of the prerequisite edge, so
        # its own node carries no prerequisites from it.
        assert packet_node.prerequisites == ()
        issue_node = next(
            n for n in graph.nodes if n.node_id == issue_node_id("INFRA-1")
        )
        # INFRA-1 is the DEPENDENT side -- the prerequisite fact is
        # equally untouched by the sibling parent row.
        assert issue_node.prerequisites == (packet_node_id("packet-a"),)

    def test_upsert_edge_in_converges_parent_and_prerequisite_independently(
        self, database: Database
    ) -> None:
        """INFRA-349 (Sol correction 518079a3, packet 2), required test
        (1): ``WorkGraphStore.upsert_edge_in`` itself -- not just a raw
        INSERT -- must be able to write both a 'parent' and a
        'prerequisite' row for the IDENTICAL endpoint pair, and replay
        either one any number of times, without either kind ever
        overwriting, suppressing, or reinterpreting the other."""

        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        from_node = packet_node_id("packet-a")
        to_node = issue_node_id("INFRA-1")

        store.upsert_edge(
            from_node=from_node, to_node=to_node, project_key=PROJECT, kind="parent"
        )
        store.upsert_edge(
            from_node=from_node,
            to_node=to_node,
            project_key=PROJECT,
            kind="prerequisite",
        )
        # Replay both -- an idempotent upsert of an already-durable row
        # under its own kind must not disturb the sibling kind's row.
        store.upsert_edge(
            from_node=from_node, to_node=to_node, project_key=PROJECT, kind="parent"
        )
        store.upsert_edge(
            from_node=from_node,
            to_node=to_node,
            project_key=PROJECT,
            kind="prerequisite",
        )

        rows = database.execute(
            "SELECT kind, project_key FROM work_edges "
            "WHERE from_node = ? AND to_node = ? ORDER BY kind",
            (from_node, to_node),
        ).fetchall()
        assert [(str(row["kind"]), str(row["project_key"])) for row in rows] == [
            ("parent", PROJECT),
            ("prerequisite", PROJECT),
        ]

    def test_single_parent_unique_index_refuses_a_second_parent_for_the_same_child(
        self, database: Database
    ) -> None:
        """INFRA-349 (Sol correction 518079a3, packet 2), required test
        (3): migration 0110's partial unique index enforces at most one
        graph-visible parent per child node GOING FORWARD -- a second
        ``kind='parent'`` edge from the same ``from_node`` to a
        DIFFERENT ``to_node`` is refused outright, never silently
        accepted as a second parent fact."""

        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        from_node = packet_node_id("packet-a")
        store.upsert_edge(
            from_node=from_node,
            to_node=issue_node_id("INFRA-1"),
            project_key=PROJECT,
            kind="parent",
        )

        with (
            pytest.raises(sqlite3.IntegrityError),
            database.transaction() as connection,
        ):
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (from_node, issue_node_id("INFRA-2"), PROJECT, NOW.isoformat()),
            )

        # The original parent fact is untouched by the refused insert.
        rows = database.execute(
            "SELECT to_node FROM work_edges WHERE from_node = ? AND kind = 'parent'",
            (from_node,),
        ).fetchall()
        assert [str(row["to_node"]) for row in rows] == [issue_node_id("INFRA-1")]

    def test_build_graph_fails_closed_on_historical_multiple_parent_facts(
        self, database: Database
    ) -> None:
        """INFRA-349 (Sol correction 518079a3, packet 2), required test
        (3): migration 0110's unique index cannot retroactively repair a
        database that already reached this shape carrying more than one
        ``kind='parent'`` row for the same child (written before that
        index existed). ``build_graph`` must fail closed
        deterministically for that node -- ``parent_node_id=None`` and a
        stable "multiple parent facts" parked reason -- rather than an
        unordered last-row-wins pick. The unique index is dropped here
        purely to stage that historical shape; it is not a normal write
        path any caller can reach."""

        seed_issue(database, "INFRA-1", state="in_development")
        seed_issue(database, "INFRA-2", state="in_development")
        seed_packet(
            database,
            "packet-a",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/a.py"],
        )
        with database.transaction() as connection:
            connection.execute("DROP INDEX work_edges_single_parent_idx")
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (
                    packet_node_id("packet-a"),
                    issue_node_id("INFRA-1"),
                    PROJECT,
                    NOW.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (
                    packet_node_id("packet-a"),
                    issue_node_id("INFRA-2"),
                    PROJECT,
                    NOW.isoformat(),
                ),
            )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(
            n for n in graph.nodes if n.node_id == packet_node_id("packet-a")
        )
        assert node.parent_node_id is None
        assert node.parked_reason == "multiple parent facts"
        assert node.dependency_ready is False
        assert node.dispatch_eligible is False


class TestAssertEdgePairOwnerInEveryDistinctOwner:
    """INFRA-349 (Sol correction 819f87ec, packet 1, Important):
    ``assert_edge_pair_owner_in`` previously read only ONE existing row
    for the pair (``fetchone``), so when the pair already carried rows
    under more than one ``kind`` -- e.g. a caller-owned 'parent' row and
    a foreign-owned 'prerequisite' row for the IDENTICAL endpoint pair
    -- whichever row SQLite happened to return first decided the
    outcome. These tests seed both a caller-owned row and a
    foreign-owned row for the exact same pair, in BOTH insertion
    orders, and prove every writer built on the shared proof --
    ``assert_edge_pair_owner_in`` itself, ``WorkGraphStore.upsert_edge``,
    and ``SubagentPackets.create`` -- refuses with zero writes
    regardless of which row a bare ``fetchone`` would have returned
    first."""

    FROM_NODE = "packet:packet-a"
    TO_NODE = "issue:INFRA-1"

    def _seed(
        self,
        database: Database,
        *,
        kind: str,
        project_key: str,
    ) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (self.FROM_NODE, self.TO_NODE, project_key, kind, NOW.isoformat()),
            )

    def _dump(self, database: Database) -> list[tuple[object, ...]]:
        rows = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = ? AND to_node = ? ORDER BY kind",
            (self.FROM_NODE, self.TO_NODE),
        ).fetchall()
        return [tuple(row) for row in rows]

    @pytest.mark.parametrize("insertion_order", ["caller_first", "foreign_first"])
    def test_assert_edge_pair_owner_in_refuses_regardless_of_fetch_order(
        self, database: Database, insertion_order: str
    ) -> None:
        seeds = [
            ("parent", PROJECT),
            ("prerequisite", "foreign"),
        ]
        if insertion_order == "foreign_first":
            seeds.reverse()
        for kind, project_key in seeds:
            self._seed(database, kind=kind, project_key=project_key)
        before = self._dump(database)

        with (
            pytest.raises(WorkEdgeForeignOwner, match="foreign"),
            database.transaction() as connection,
        ):
            assert_edge_pair_owner_in(
                connection,
                from_node=self.FROM_NODE,
                to_node=self.TO_NODE,
                project_key=PROJECT,
            )

        assert self._dump(database) == before

    @pytest.mark.parametrize("insertion_order", ["caller_first", "foreign_first"])
    def test_upsert_edge_refuses_regardless_of_fetch_order(
        self, database: Database, insertion_order: str
    ) -> None:
        seeds = [
            ("parent", PROJECT),
            ("prerequisite", "foreign"),
        ]
        if insertion_order == "foreign_first":
            seeds.reverse()
        for kind, project_key in seeds:
            self._seed(database, kind=kind, project_key=project_key)
        before = self._dump(database)

        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        with pytest.raises(WorkEdgeForeignOwner, match="foreign"):
            store.upsert_edge(
                from_node=self.FROM_NODE,
                to_node=self.TO_NODE,
                project_key=PROJECT,
                kind="prerequisite",
            )

        assert self._dump(database) == before

    @pytest.mark.parametrize("insertion_order", ["caller_first", "foreign_first"])
    def test_subagent_packets_create_refuses_regardless_of_fetch_order(
        self, database: Database, insertion_order: str
    ) -> None:
        from hermes_orchestrator.subagent_packets import SubagentPackets

        # The pair a fresh create() for packet "packet-a" would write
        # its own kind='parent' row for: packet:packet-a -> issue:INFRA-1.
        # Deliberately NOT seeded with any kind='parent' row here --
        # that would be intercepted by ``classify_packet_parent_in``
        # (a different, already-correct proof) before
        # ``assert_edge_pair_owner_in`` is ever reached. Two OTHER
        # kinds at the identical pair -- one caller-owned, one
        # foreign-owned -- isolate the pair-ownership proof this test
        # targets, matching its own docstring's "any kind" contract.
        seeds = [
            ("prerequisite", PROJECT),
            ("annotation", "foreign"),
        ]
        if insertion_order == "foreign_first":
            seeds.reverse()
        for kind, project_key in seeds:
            self._seed(database, kind=kind, project_key=project_key)
        before = self._dump(database)

        packets = SubagentPackets(
            database,
            events=EventStore(database),
            now=lambda: NOW,
            changed_paths=lambda worktree: frozenset(),
            ids=lambda: "packet-a",
            worktree_identity=text_worktree_identity,
        )

        with pytest.raises(WorkEdgeForeignOwner, match="foreign"):
            packets.create(
                issue_id="INFRA-1",
                project_key=PROJECT,
                cell_id="cell-demo",
                session_id="11111111-2222-4333-8444-555555555555",
                generation=1,
                model_tier="sonnet",
                effort="medium",
                allowed_files=("src/hermes_orchestrator/foo.py",),
                worktree="/work/demo",
                red_test="tests/test_foo.py::test_red",
                verification=("uv run pytest tests/test_foo.py -q",),
                invariants="never touch bar.py",
                resource_note="single worker",
            )

        # Zero writes: no packet row, and the pre-existing pair is
        # byte-for-byte unchanged.
        assert (
            database.execute(
                "SELECT COUNT(*) AS n FROM subagent_packets "
                "WHERE packet_id = 'packet-a'"
            ).fetchone()["n"]
            == 0
        )
        assert self._dump(database) == before


class TestRemoveEdgeKindAware:
    """INFRA-349 (Sol correction 819f87ec, packet 2, Important):
    ``WorkGraphStore.remove_edge``/``remove_edge_in`` read and delete
    the EXACT ``(from_node, to_node, kind)`` triple -- a 'parent' and a
    'prerequisite' fact at the IDENTICAL endpoint pair (migration 0109's
    own coexistence guarantee) must survive each other's removal."""

    def _seed_both_kinds(
        self, database: Database, *, from_node: str, to_node: str
    ) -> None:
        with database.transaction() as connection:
            for kind in ("parent", "prerequisite"):
                connection.execute(
                    "INSERT INTO work_edges "
                    "(from_node, to_node, project_key, kind, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (from_node, to_node, PROJECT, kind, NOW.isoformat()),
                )

    def _kinds_present(
        self, database: Database, *, from_node: str, to_node: str
    ) -> list[str]:
        rows = database.execute(
            "SELECT kind FROM work_edges WHERE from_node = ? AND to_node = ? "
            "ORDER BY kind",
            (from_node, to_node),
        ).fetchall()
        return [str(row["kind"]) for row in rows]

    def test_removing_prerequisite_leaves_parent_graph_visible_readiness_only(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "packet-a",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/a.py"],
        )
        from_node = packet_node_id("packet-a")
        to_node = issue_node_id("INFRA-1")
        self._seed_both_kinds(database, from_node=from_node, to_node=to_node)

        before = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        issue_before = next(n for n in before.nodes if n.node_id == to_node)
        packet_before = next(n for n in before.nodes if n.node_id == from_node)
        assert issue_before.prerequisites == (from_node,)
        assert packet_before.parent_node_id == to_node

        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.remove_edge(from_node=from_node, to_node=to_node, kind="prerequisite")

        assert self._kinds_present(database, from_node=from_node, to_node=to_node) == [
            "parent"
        ]

        after = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        issue_after = next(n for n in after.nodes if n.node_id == to_node)
        packet_after = next(n for n in after.nodes if n.node_id == from_node)
        # Only readiness changed -- the prerequisite is gone.
        assert issue_after.prerequisites == ()
        # The parent fact is untouched -- still graph-visible.
        assert packet_after.parent_node_id == to_node

    def test_removing_parent_leaves_prerequisite_unchanged_still_in_readiness(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "packet-a",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/a.py"],
        )
        from_node = packet_node_id("packet-a")
        to_node = issue_node_id("INFRA-1")
        self._seed_both_kinds(database, from_node=from_node, to_node=to_node)

        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.remove_edge(from_node=from_node, to_node=to_node, kind="parent")

        assert self._kinds_present(database, from_node=from_node, to_node=to_node) == [
            "prerequisite"
        ]

        after = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        issue_after = next(n for n in after.nodes if n.node_id == to_node)
        packet_after = next(n for n in after.nodes if n.node_id == from_node)
        # The prerequisite (and the readiness it drives) is untouched.
        assert issue_after.prerequisites == (from_node,)
        # The parent fact is gone.
        assert packet_after.parent_node_id is None

    def test_default_kind_is_prerequisite_for_existing_callers(
        self, database: Database
    ) -> None:
        """Every caller written before this correction called
        ``remove_edge`` with no ``kind`` argument at all -- the default
        must keep their exact prior behavior: removing the
        ``kind='prerequisite'`` row, never the sibling ``'parent'``
        row, at the identical endpoint pair."""

        from_node = packet_node_id("packet-a")
        to_node = issue_node_id("INFRA-1")
        self._seed_both_kinds(database, from_node=from_node, to_node=to_node)

        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.remove_edge(from_node=from_node, to_node=to_node)

        assert self._kinds_present(database, from_node=from_node, to_node=to_node) == [
            "parent"
        ]

    def test_idempotent_removal_of_an_absent_exact_kind_never_touches_the_sibling(
        self, database: Database
    ) -> None:
        from_node = packet_node_id("packet-a")
        to_node = issue_node_id("INFRA-1")
        self._seed_both_kinds(database, from_node=from_node, to_node=to_node)

        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        # Remove the prerequisite once -- the parent survives.
        store.remove_edge(from_node=from_node, to_node=to_node, kind="prerequisite")
        before = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = ? AND to_node = ?",
            (from_node, to_node),
        ).fetchall()
        before_dump = [tuple(row) for row in before]
        events_before = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'work_graph.edge_removed'"
        )

        # A second removal of the SAME (now-absent) exact kind is a
        # no-op: zero rows deleted, no new event, the sibling untouched.
        store.remove_edge(from_node=from_node, to_node=to_node, kind="prerequisite")

        after = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = ? AND to_node = ?",
            (from_node, to_node),
        ).fetchall()
        after_dump = [tuple(row) for row in after]
        assert after_dump == before_dump
        events_after = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'work_graph.edge_removed'"
        )
        assert events_after == events_before

        # Removing an exact kind that never existed at all (neither
        # 'parent' nor 'prerequisite') is equally a no-op.
        store.remove_edge(from_node=from_node, to_node=to_node, kind="annotation")
        after_again = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = ? AND to_node = ?",
            (from_node, to_node),
        ).fetchall()
        assert [tuple(row) for row in after_again] == before_dump

    def test_edge_removed_event_aggregate_id_and_payload_carry_the_exact_kind(
        self, database: Database
    ) -> None:
        from_node = packet_node_id("packet-a")
        to_node = issue_node_id("INFRA-1")
        self._seed_both_kinds(database, from_node=from_node, to_node=to_node)

        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.remove_edge(from_node=from_node, to_node=to_node, kind="parent")

        event = database.execute(
            "SELECT aggregate_id, payload_json FROM events "
            "WHERE event_type = 'work_graph.edge_removed' ORDER BY sequence DESC "
            "LIMIT 1"
        ).fetchone()
        assert str(event["aggregate_id"]) == f"{from_node}->{to_node}#parent"
        payload = json.loads(str(event["payload_json"]))
        assert payload["kind"] == "parent"
        assert payload["from_node"] == from_node
        assert payload["to_node"] == to_node

    def test_edge_upserted_event_aggregate_id_and_payload_carry_the_exact_kind(
        self, database: Database
    ) -> None:
        from_node = packet_node_id("packet-a")
        to_node = issue_node_id("INFRA-1")

        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_edge(
            from_node=from_node, to_node=to_node, project_key=PROJECT, kind="parent"
        )
        store.upsert_edge(
            from_node=from_node,
            to_node=to_node,
            project_key=PROJECT,
            kind="prerequisite",
        )

        events = database.execute(
            "SELECT aggregate_id, payload_json FROM events "
            "WHERE event_type = 'work_graph.edge_upserted' ORDER BY sequence"
        ).fetchall()
        aggregate_ids = [str(row["aggregate_id"]) for row in events]
        assert aggregate_ids == [
            f"{from_node}->{to_node}#parent",
            f"{from_node}->{to_node}#prerequisite",
        ]
        for row in events:
            payload = json.loads(str(row["payload_json"]))
            assert payload["kind"] in {"parent", "prerequisite"}
            assert row["aggregate_id"].endswith(f"#{payload['kind']}")


class TestClassifyPacketParentIn:
    """INFRA-349 (Sol correction 69e54e2a, packet 2, Important): the ONE
    shared read every parent writer (``SubagentPackets.create``,
    ``SubagentPackets.backfill_parent_edges``,
    ``graph_lifecycle.backfill_packet_parent_edges_in``) now preflights
    its own insert with -- distinguishing exact, missing, and
    conflicting parent facts by reading EVERY ``kind='parent'`` row for
    the packet's own ``from_node``, not only the expected endpoint
    pair."""

    def _seed_parent_edge(
        self,
        database: Database,
        *,
        packet_id: str,
        issue_id: str,
        project_key: str = PROJECT,
    ) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (
                    packet_node_id(packet_id),
                    issue_node_id(issue_id),
                    project_key,
                    NOW.isoformat(),
                ),
            )

    def test_classifies_missing_when_no_parent_row_exists(
        self, database: Database
    ) -> None:
        with database.transaction() as connection:
            classification = classify_packet_parent_in(
                connection,
                packet_id="no-parent-yet",
                issue_id="INFRA-1",
                project_key=PROJECT,
            )
        assert classification == "missing"

    def test_classifies_exact_when_the_expected_pair_already_exists(
        self, database: Database
    ) -> None:
        self._seed_parent_edge(database, packet_id="p1", issue_id="INFRA-1")

        with database.transaction() as connection:
            classification = classify_packet_parent_in(
                connection,
                packet_id="p1",
                issue_id="INFRA-1",
                project_key=PROJECT,
            )
        assert classification == "exact"

    def test_classifies_conflict_for_a_same_project_wrong_parent(
        self, database: Database
    ) -> None:
        """Sol's exact reproduction: ``packet:packet-1 -> issue:WRONG``
        already exists (same project) when the caller expects
        ``issue:RIGHT`` -- this is the shape ``assert_edge_pair_owner_in``
        alone could never catch, because it only ever compares the
        EXPECTED endpoint pair against itself."""

        self._seed_parent_edge(database, packet_id="packet-1", issue_id="WRONG")

        with database.transaction() as connection:
            classification = classify_packet_parent_in(
                connection,
                packet_id="packet-1",
                issue_id="RIGHT",
                project_key=PROJECT,
            )
        assert classification == f"conflict:{issue_node_id('WRONG')}/{PROJECT}"
        to_node, project_key = parse_packet_parent_conflict(classification)
        assert (to_node, project_key) == (issue_node_id("WRONG"), PROJECT)

    def test_classifies_conflict_for_a_foreign_project_same_issue(
        self, database: Database
    ) -> None:
        """Same ``to_node``, different ``project_key`` is ALSO a
        conflict -- an exact match requires both to agree."""

        self._seed_parent_edge(
            database, packet_id="p2", issue_id="INFRA-1", project_key="foreign"
        )

        with database.transaction() as connection:
            classification = classify_packet_parent_in(
                connection,
                packet_id="p2",
                issue_id="INFRA-1",
                project_key=PROJECT,
            )
        assert classification == f"conflict:{issue_node_id('INFRA-1')}/foreign"

    def test_parse_packet_parent_conflict_refuses_a_non_conflict_classification(
        self,
    ) -> None:
        with pytest.raises(ValueError, match="not a conflict"):
            parse_packet_parent_conflict("missing")

    def test_packet_parent_conflict_message_names_expected_and_actual(self) -> None:
        exc = PacketParentConflict(
            "packet-1",
            expected_to_node="issue:RIGHT",
            expected_project_key="demo",
            actual_to_node="issue:WRONG",
            actual_project_key="demo",
        )
        message = str(exc)
        assert "packet-1" in message
        assert "issue:RIGHT" in message
        assert "issue:WRONG" in message


class TestObsoletePackets:
    """INFRA-253 correction: a planned/returned packet whose parent
    issue is terminal (``done``) or unadmitted is obsolete -- it must
    never surface as ready, eligible, or selected for dispatch, but a
    live reservation on the same issue is untouched."""

    def test_planned_packets_of_terminal_issues_are_obsolete_and_never_ready_eligible_or_selected(  # noqa: E501
        self, database: Database
    ) -> None:
        seed_issue(database, "OLD-A", state="done")
        seed_packet(
            database,
            "a1",
            issue_id="OLD-A",
            state="planned",
            allowed_files=["src/a1.py"],
        )
        seed_packet(
            database,
            "a2",
            issue_id="OLD-A",
            state="planned",
            allowed_files=["src/a2.py"],
            depends_on=["a1"],
        )
        seed_issue(database, "INFRA-B", state="in_development")
        seed_packet(
            database,
            "b-planned",
            issue_id="INFRA-B",
            state="planned",
            allowed_files=["src/b-planned.py"],
        )
        seed_packet(
            database,
            "b-reserved",
            issue_id="INFRA-B",
            state="reserved",
            allowed_files=["src/b-reserved.py"],
        )
        seed_packet(
            database,
            "c1",
            issue_id="UNADMITTED-C",
            state="planned",
            allowed_files=["src/c1.py"],
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        nodes_by_id = {node.node_id: node for node in graph.nodes}

        a1_id = packet_node_id("a1")
        a2_id = packet_node_id("a2")
        c1_id = packet_node_id("c1")
        b_planned_id = packet_node_id("b-planned")
        b_reserved_id = packet_node_id("b-reserved")

        for node_id, reason in (
            (a1_id, "obsolete: issue OLD-A is done"),
            (a2_id, "obsolete: issue OLD-A is done"),
            (c1_id, "obsolete: issue UNADMITTED-C is not admitted"),
        ):
            node = nodes_by_id[node_id]
            assert node.state == "cancelled"
            assert node.dispatch_eligible is False
            assert node.parked_reason == reason
            assert node_id not in graph.ready
            assert node_id not in graph.eligible

        b_planned_node = nodes_by_id[b_planned_id]
        assert b_planned_node.state == "ready"
        assert b_planned_node.dispatch_eligible is True
        assert b_planned_id in graph.ready
        assert b_planned_id in graph.eligible

        b_reserved_node = nodes_by_id[b_reserved_id]
        assert b_reserved_node.state == "running"
        assert b_reserved_id in graph.running

        selection = select_dispatch(graph)
        assert selection.selected == (b_planned_id,)
        assert a1_id not in selection.selected
        assert a2_id not in selection.selected
        assert c1_id not in selection.selected

    def test_a_returned_packet_of_a_done_issue_is_obsolete_not_in_review(
        self, database: Database
    ) -> None:
        seed_issue(database, "OLD-A", state="done")
        seed_packet(
            database,
            "returned-a",
            issue_id="OLD-A",
            state="returned",
            allowed_files=["src/returned.py"],
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(
            n for n in graph.nodes if n.node_id == packet_node_id("returned-a")
        )
        assert node.state == "cancelled"
        assert node.state != "review"
        assert node.dispatch_eligible is False
        assert node.parked_reason == "obsolete: issue OLD-A is done"

    def test_reserved_packets_of_done_issues_stay_running(
        self, database: Database
    ) -> None:
        seed_issue(database, "OLD-A", state="done")
        seed_packet(
            database,
            "reserved-a",
            issue_id="OLD-A",
            state="reserved",
            allowed_files=["src/reserved.py"],
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node_id = packet_node_id("reserved-a")
        node = next(n for n in graph.nodes if n.node_id == node_id)
        assert node.state == "running"
        assert node.parked_reason is None
        assert node_id in graph.running

    def test_obsolete_packets_do_not_count_against_child_slots(
        self, database: Database
    ) -> None:
        seed_issue(database, "OLD-A", state="done")
        for index in range(MAX_ACTIVE_CHILDREN):
            seed_packet(
                database,
                f"obsolete-{index}",
                issue_id="OLD-A",
                state="planned",
                allowed_files=[f"src/obsolete_{index}.py"],
            )
        seed_issue(database, "INFRA-B", state="in_development")
        seed_packet(
            database,
            "current",
            issue_id="INFRA-B",
            state="planned",
            allowed_files=["src/current.py"],
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        current_id = packet_node_id("current")
        node = next(n for n in graph.nodes if n.node_id == current_id)
        assert node.state == "ready"
        assert node.dispatch_eligible is True
        assert node.parked_reason is None
        assert current_id in graph.eligible


class TestRoadmapAndStore:
    def test_roadmap_node_blocked_until_prerequisite_issue_is_done(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        roadmap_id = roadmap_node_id("phase-2")
        store.upsert_node(
            node_id=roadmap_id, project_key=PROJECT, title="Phase 2"
        )
        store.upsert_edge(
            from_node=issue_node_id("INFRA-1"),
            to_node=roadmap_id,
            project_key=PROJECT,
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(n for n in graph.nodes if n.node_id == roadmap_id)
        assert node.dependency_ready is False
        assert roadmap_id not in graph.eligible
        assert node.parked_reason == "waiting on issue:INFRA-1"

        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'done' "
                "WHERE issue_id = 'INFRA-1'",
            )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(n for n in graph.nodes if n.node_id == roadmap_id)
        assert node.dependency_ready is True
        assert node.state == "ready"
        assert roadmap_id not in graph.eligible
        assert node.parked_reason == "missing execution binding"

    def test_cycle_between_two_roadmap_nodes_is_never_ready(
        self, database: Database
    ) -> None:
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        a = roadmap_node_id("a")
        b = roadmap_node_id("b")
        store.upsert_node(node_id=a, project_key=PROJECT, title="A")
        store.upsert_node(node_id=b, project_key=PROJECT, title="B")
        store.upsert_edge(from_node=a, to_node=b, project_key=PROJECT)
        store.upsert_edge(from_node=b, to_node=a, project_key=PROJECT)

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        assert graph.cycles == ((a, b),)
        for node_id in (a, b):
            node = next(n for n in graph.nodes if n.node_id == node_id)
            assert node.dependency_ready is False
            assert node_id not in graph.ready
            other = b if node_id == a else a
            assert node.parked_reason == f"cycle with {other}"

    def test_unresolved_prerequisite_is_recorded_and_never_ready(
        self, database: Database
    ) -> None:
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        node_id = roadmap_node_id("dangling")
        store.upsert_node(node_id=node_id, project_key=PROJECT, title="Dangling")
        missing = roadmap_node_id("ghost")
        store.upsert_edge(
            from_node=missing, to_node=node_id, project_key=PROJECT
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        assert (node_id, missing) in graph.unresolved
        node = next(n for n in graph.nodes if n.node_id == node_id)
        assert node.dependency_ready is False
        assert node_id not in graph.ready
        assert node.parked_reason == f"unresolved prerequisite {missing}"

    def test_optional_roadmap_node_is_never_eligible(
        self, database: Database
    ) -> None:
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        node_id = roadmap_node_id("nice-to-have")
        store.upsert_node(
            node_id=node_id, project_key=PROJECT, title="Nice", optional=True
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(n for n in graph.nodes if n.node_id == node_id)
        assert node.dependency_ready is True
        assert node.state == "ready"
        assert node_id not in graph.eligible
        assert node.parked_reason == "not authorized (optional)"

    def test_upsert_node_refuses_non_roadmap_ids(self, database: Database) -> None:
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        with pytest.raises(ValueError):
            store.upsert_node(
                node_id=issue_node_id("INFRA-9"),
                project_key=PROJECT,
                title="nope",
            )

    def test_upsert_edge_refuses_self_edge(self, database: Database) -> None:
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        node_id = roadmap_node_id("solo")
        store.upsert_node(node_id=node_id, project_key=PROJECT, title="Solo")
        with pytest.raises(ValueError):
            store.upsert_edge(
                from_node=node_id, to_node=node_id, project_key=PROJECT
            )

    def test_set_state_validates_state_and_scope(self, database: Database) -> None:
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        node_id = roadmap_node_id("gated")
        store.upsert_node(node_id=node_id, project_key=PROJECT, title="Gated")

        with pytest.raises(ValueError):
            store.set_state(node_id, "not-a-real-state")
        with pytest.raises(ValueError):
            store.set_state(issue_node_id("INFRA-9"), "blocked")
        with pytest.raises(ValueError):
            store.set_state(roadmap_node_id("missing"), "blocked")

        store.set_state(node_id, "blocked", reason="waiting on legal review")
        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(n for n in graph.nodes if n.node_id == node_id)
        assert node.state == "blocked"
        assert node.parked_reason == "blocked: waiting on legal review"
        assert graph.blocked[node_id] == "blocked: waiting on legal review"

        for state in ROADMAP_STATES:
            store.set_state(node_id, state)


class TestNodePriority:
    """INFRA-253 (scheduler dispatch ordering): ``WorkNode.priority`` is
    derived live -- from ``admitted_issues.priority`` for an issue node,
    from that same column on the packet's parent issue for a packet
    node -- and is ``None`` for a roadmap node."""

    def test_issue_priority_is_read_from_admitted_issues(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued", priority=3)

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(n for n in graph.nodes if n.node_id == issue_node_id("INFRA-1"))
        assert node.priority == 3

    def test_packet_priority_is_read_from_its_parent_issue(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development", priority=2)
        seed_packet(
            database,
            "packet-a",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/a.py"],
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(
            n for n in graph.nodes if n.node_id == packet_node_id("packet-a")
        )
        assert node.priority == 2

    def test_roadmap_node_priority_is_always_none(self, database: Database) -> None:
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        node_id = roadmap_node_id("phase-x")
        store.upsert_node(node_id=node_id, project_key=PROJECT, title="Phase X")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(n for n in graph.nodes if n.node_id == node_id)
        assert node.priority is None

    def test_priority_as_dict_round_trips(self, database: Database) -> None:
        seed_issue(database, "INFRA-1", state="queued", priority=4)

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(n for n in graph.nodes if n.node_id == issue_node_id("INFRA-1"))
        assert node.as_dict()["priority"] == 4


def test_restart_consistency_produces_an_identical_graph(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    database = Database.open(db_path)
    try:
        seed_issue(database, "INFRA-1", state="queued")
        seed_packet(
            database,
            "packet-a",
            issue_id="INFRA-1",
            state="reserved",
            allowed_files=["src/a.py"],
        )
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        roadmap_id = roadmap_node_id("phase-3")
        store.upsert_node(node_id=roadmap_id, project_key=PROJECT, title="Phase 3")
        store.upsert_edge(
            from_node=packet_node_id("packet-a"),
            to_node=roadmap_id,
            project_key=PROJECT,
        )
        first = build_graph(database, PROJECT, now=NOW, slot_limit=6).as_dict()
    finally:
        database.close()

    reopened = Database.open(db_path)
    try:
        second = build_graph(reopened, PROJECT, now=NOW, slot_limit=6).as_dict()
    finally:
        reopened.close()

    assert first == second


class TestIssueExecutionActive:
    """INFRA-274: ``issue_execution_active`` is a pure read-only
    predicate over the derived graph -- it never writes, and an
    issue's own derived ``issue:`` node is never itself a stored
    ``work_nodes`` row (that table only ever holds ``kind = 'roadmap'``
    rows), so ``NODE_TERMINAL`` only fires for a roadmap node an
    operator explicitly linked to the issue via ``work_nodes.issue_id``.
    """

    def test_in_development_issue_is_active(self, database: Database) -> None:
        seed_issue(database, "INFRA-1", state="in_development")

        identity = issue_execution_active(
            database, project_key=PROJECT, issue_id="INFRA-1"
        )

        assert identity == ExecutionIdentity(
            node_id=issue_node_id("INFRA-1"), active=True, reason=ISSUE_ACTIVE
        )

    def test_done_issue_is_terminal(self, database: Database) -> None:
        seed_issue(database, "INFRA-2", state="done")

        identity = issue_execution_active(
            database, project_key=PROJECT, issue_id="INFRA-2"
        )

        assert identity.node_id == issue_node_id("INFRA-2")
        assert identity.active is False
        assert identity.reason == ISSUE_TERMINAL

    def test_unadmitted_issue_is_unknown(self, database: Database) -> None:
        identity = issue_execution_active(
            database, project_key=PROJECT, issue_id="INFRA-404"
        )

        assert identity == ExecutionIdentity(
            node_id=issue_node_id("INFRA-404"), active=False, reason=ISSUE_UNKNOWN
        )

    def test_issue_scoped_to_project_key(self, database: Database) -> None:
        seed_issue(database, "INFRA-3", state="in_development", project_key="other")

        identity = issue_execution_active(
            database, project_key=PROJECT, issue_id="INFRA-3"
        )

        assert identity.active is False
        assert identity.reason == ISSUE_UNKNOWN

    def test_terminal_linked_roadmap_node_reports_node_terminal(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-4", state="in_development")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        follow_up_id = roadmap_node_id("infra-4-follow-up")
        store.upsert_node(
            node_id=follow_up_id,
            project_key=PROJECT,
            title="Follow-up",
            issue_id="INFRA-4",
            state="done",
        )

        identity = issue_execution_active(
            database, project_key=PROJECT, issue_id="INFRA-4"
        )

        assert identity.node_id == issue_node_id("INFRA-4")
        assert identity.active is False
        assert identity.reason == NODE_TERMINAL

    def test_non_terminal_linked_roadmap_node_stays_active(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-5", state="in_development")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        follow_up_id = roadmap_node_id("infra-5-follow-up")
        store.upsert_node(
            node_id=follow_up_id,
            project_key=PROJECT,
            title="Follow-up",
            issue_id="INFRA-5",
            state="running",
        )

        identity = issue_execution_active(
            database, project_key=PROJECT, issue_id="INFRA-5"
        )

        assert identity.active is True
        assert identity.reason == ISSUE_ACTIVE

    def test_terminal_issue_takes_precedence_over_a_non_terminal_linked_node(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-6", state="done")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        follow_up_id = roadmap_node_id("infra-6-follow-up")
        store.upsert_node(
            node_id=follow_up_id,
            project_key=PROJECT,
            title="Follow-up",
            issue_id="INFRA-6",
            state="planned",
        )

        identity = issue_execution_active(
            database, project_key=PROJECT, issue_id="INFRA-6"
        )

        assert identity.active is False
        assert identity.reason == ISSUE_TERMINAL

    def test_works_with_an_open_connection_inside_a_transaction(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-7", state="in_development")

        with database.transaction() as connection:
            identity = issue_execution_active(
                connection, project_key=PROJECT, issue_id="INFRA-7"
            )

        assert identity.active is True
        assert identity.reason == ISSUE_ACTIVE

    def test_link_follow_up_in_composes_upsert_node_and_edge_on_one_connection(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-8", state="in_development")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        follow_up_node_id = roadmap_node_id("infra-8-follow-up")

        with database.transaction() as connection:
            node = store.link_follow_up_in(
                connection,
                project_key=PROJECT,
                parent_issue_id="INFRA-8",
                follow_up_issue_id="INFRA-9",
                node_id=follow_up_node_id,
                title="INFRA-9 follow-up",
            )

        assert node.node_id == follow_up_node_id
        assert node.issue_id == "INFRA-9"

        edge_row = database.execute(
            "SELECT from_node, to_node FROM work_edges "
            "WHERE from_node = ? AND to_node = ?",
            (issue_node_id("INFRA-8"), follow_up_node_id),
        ).fetchone()
        assert edge_row is not None

        # The follow-up issue itself is not yet admitted, so its own
        # derived identity is unknown -- but the linked roadmap node
        # (state "planned", non-terminal) does not change that.
        identity = issue_execution_active(
            database, project_key=PROJECT, issue_id="INFRA-9"
        )
        assert identity.reason == ISSUE_UNKNOWN


def _bind_alias_to_issue(
    database: Database,
    *,
    issue_id: str,
    alias_id: str,
    authorized: bool = True,
    optional: bool = False,
    claims: tuple[str, ...] = (),
) -> WorkGraphStore:
    """Create one roadmap alias bound to ``issue_id``'s execution node --
    the same two-step primitive :mod:`tests.test_graph_claims_capacity`
    uses (``WorkGraphStore.upsert_node`` then ``graph_lifecycle.bind_node``),
    inlined here so :class:`TestReviewReadiness` stays self-contained."""

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id=alias_id,
        project_key=PROJECT,
        title=alias_id,
        issue_id=issue_id,
        authorized=authorized,
        optional=optional,
        claims=claims,
    )
    bind_node(
        database,
        node_id=alias_id,
        execution_node=issue_node_id(issue_id),
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )
    return store


class TestReviewReadiness:
    """INFRA-339: review is an executable part of the project dependency
    graph -- ``review_readiness`` gates when a review of one issue may
    START, over exactly :data:`REVIEW_READINESS_BLOCKING_PREFIXES`
    (a prerequisite, structural, or authorization defect), never a
    capacity/lane/claim reason."""

    def test_permitted_with_no_bound_alias_and_active_execution(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-20", state="in_development")

        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-20", now=NOW
        )

        assert readiness == ReviewReadiness(permitted=True, reason=None, node_id=None)

    def test_permitted_when_the_issue_itself_is_already_in_review(
        self, database: Database
    ) -> None:
        # Dispatch eligibility would say no ("in review" parks it) -- but
        # that is deliberately the wrong question for review admission,
        # which this issue, with no bound alias at all, must still pass.
        seed_issue(database, "INFRA-21", state="review")

        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-21", now=NOW
        )

        assert readiness.permitted is True

    def test_blocked_when_execution_identity_is_terminal(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-22", state="done")

        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-22", now=NOW
        )

        assert readiness == ReviewReadiness(
            permitted=False,
            reason=ISSUE_TERMINAL,
            node_id=issue_node_id("INFRA-22"),
        )

    def test_permitted_when_execution_identity_is_unknown(
        self, database: Database
    ) -> None:
        # ISSUE_UNKNOWN (no ``admitted_issues`` row at all) is an
        # ABSENCE of graph data, never evidence of termination -- unlike
        # ISSUE_TERMINAL/NODE_TERMINAL, it must never universally refuse
        # a review for a project/issue this graph simply does not track.
        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-404", now=NOW
        )

        assert readiness == ReviewReadiness(permitted=True, reason=None, node_id=None)

    def test_blocked_when_a_linked_roadmap_node_is_terminal(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-23", state="review")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_node(
            node_id=roadmap_node_id("infra-23-evidence"),
            project_key=PROJECT,
            title="Evidence",
            issue_id="INFRA-23",
            state="done",
        )

        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-23", now=NOW
        )

        assert readiness == ReviewReadiness(
            permitted=False,
            reason=NODE_TERMINAL,
            node_id=issue_node_id("INFRA-23"),
        )

    def test_blocked_waiting_on_bound_aliass_undone_prerequisite(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-24", state="review")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        prereq_id = roadmap_node_id("infra-24-prereq")
        alias_id = roadmap_node_id("infra-24-alias")
        store.upsert_node(node_id=prereq_id, project_key=PROJECT, title="Prereq")
        _bind_alias_to_issue(database, issue_id="INFRA-24", alias_id=alias_id)
        store.upsert_edge(from_node=prereq_id, to_node=alias_id, project_key=PROJECT)

        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-24", now=NOW
        )

        assert readiness.permitted is False
        assert readiness.reason == f"waiting on {prereq_id}"
        assert readiness.reason.startswith(REVIEW_READINESS_BLOCKING_PREFIXES)
        assert readiness.node_id == alias_id

        # Once the prerequisite is done the same review is permitted --
        # no new binding, no re-registration, just the graph catching up.
        store.set_state(prereq_id, "done")

        released = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-24", now=NOW
        )
        assert released == ReviewReadiness(permitted=True, reason=None, node_id=None)

    def test_blocked_cycle_with_on_bound_alias(self, database: Database) -> None:
        seed_issue(database, "INFRA-25", state="in_development")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        other_id = roadmap_node_id("infra-25-other")
        alias_id = roadmap_node_id("infra-25-alias")
        store.upsert_node(node_id=other_id, project_key=PROJECT, title="Other")
        _bind_alias_to_issue(database, issue_id="INFRA-25", alias_id=alias_id)
        store.upsert_edge(from_node=alias_id, to_node=other_id, project_key=PROJECT)
        store.upsert_edge(from_node=other_id, to_node=alias_id, project_key=PROJECT)

        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-25", now=NOW
        )

        assert readiness.permitted is False
        assert readiness.reason == f"cycle with {other_id}"
        assert readiness.node_id == alias_id

    def test_blocked_unresolved_prerequisite_on_bound_alias(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-26", state="in_development")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        alias_id = roadmap_node_id("infra-26-alias")
        _bind_alias_to_issue(database, issue_id="INFRA-26", alias_id=alias_id)
        ghost_id = roadmap_node_id("infra-26-ghost")
        store.upsert_edge(from_node=ghost_id, to_node=alias_id, project_key=PROJECT)

        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-26", now=NOW
        )

        assert readiness.permitted is False
        assert readiness.reason == f"unresolved prerequisite {ghost_id}"
        assert readiness.node_id == alias_id

    def test_blocked_not_authorized_on_bound_alias(self, database: Database) -> None:
        seed_issue(database, "INFRA-27", state="review")
        alias_id = roadmap_node_id("infra-27-alias")
        _bind_alias_to_issue(
            database, issue_id="INFRA-27", alias_id=alias_id, authorized=False
        )

        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-27", now=NOW
        )

        assert readiness.permitted is False
        assert readiness.reason == "not authorized"
        assert readiness.node_id == alias_id

    def test_blocked_not_authorized_optional_on_bound_alias(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-28", state="review")
        alias_id = roadmap_node_id("infra-28-alias")
        _bind_alias_to_issue(
            database, issue_id="INFRA-28", alias_id=alias_id, optional=True
        )

        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-28", now=NOW
        )

        assert readiness.permitted is False
        assert readiness.reason == "not authorized (optional)"
        assert readiness.node_id == alias_id

    def test_blocked_scope_changed_on_bound_alias(self, database: Database) -> None:
        seed_issue(database, "INFRA-29", state="in_development")
        alias_id = roadmap_node_id("infra-29-alias")
        store = _bind_alias_to_issue(database, issue_id="INFRA-29", alias_id=alias_id)
        # Scope drift behind the binding's back -- an edit through the
        # supported upsert with no renewal.
        store.upsert_node(
            node_id=alias_id,
            project_key=PROJECT,
            title=alias_id,
            issue_id="INFRA-29",
            claims=("file:src/drifted.py",),
        )

        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-29", now=NOW
        )

        assert readiness.permitted is False
        assert readiness.reason == "scope changed; explicit binding renewal required"
        assert readiness.node_id == alias_id

    def test_permitted_despite_a_resource_conflict_on_bound_alias(
        self, database: Database
    ) -> None:
        # Capacity/claim reasons never block a review of already-running
        # work -- only a genuine prerequisite/structure/authorization
        # defect does. Seeded "queued" (not yet running) so the alias's
        # own conflict text survives visibly on the graph node -- once
        # the executor itself is running/review, the SAME alias's
        # parked_reason is masked to "execution is running"/"in review"
        # regardless (see ``TestAliasNeverConflictsWithOwnExecutor`` in
        # ``tests/test_graph_claims_capacity.py``), which is an even
        # easier "not one of the blocking prefixes" case -- this variant
        # additionally proves the LITERAL conflict text, when visible,
        # is still never mistaken for a blocking reason.
        # INFRA-349: the conflicting reserved packet belongs to ANOTHER
        # running issue -- a packet of the alias's own issue is its
        # child and never conflicts with it any more.
        seed_issue(database, "INFRA-30", state="queued")
        seed_issue(database, "INFRA-30-OTHER", state="in_development")
        # INFRA-371 correction 34c0d70b (packet 4): planned while the alias
        # first-binds (a reserved packet refuses that bind typed), then
        # moved to ``reserved`` so build_graph sees the claim holder.
        seed_packet(
            database,
            "infra-30-packet",
            issue_id="INFRA-30-OTHER",
            state="planned",
            allowed_files=["src/shared.py"],
            worktree="/shared-checkout",
        )
        alias_id = roadmap_node_id("infra-30-alias")
        _bind_alias_to_issue(
            database,
            issue_id="INFRA-30",
            alias_id=alias_id,
            claims=("worktree:/shared-checkout",),
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET state='reserved' WHERE packet_id=?",
                ("infra-30-packet",),
            )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        alias = next(n for n in graph.nodes if n.node_id == alias_id)
        assert alias.dispatch_eligible is False
        assert "conflict" in (alias.parked_reason or "")
        assert not (alias.parked_reason or "").startswith(
            REVIEW_READINESS_BLOCKING_PREFIXES
        )

        readiness = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-30", now=NOW
        )

        assert readiness == ReviewReadiness(permitted=True, reason=None, node_id=None)

    def test_works_with_an_open_connection_inside_a_transaction(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-31", state="in_development")

        with database.transaction() as connection:
            readiness = review_readiness(
                connection, project_key=PROJECT, issue_id="INFRA-31", now=NOW
            )

        assert readiness.permitted is True


# --- set_state refusal for an issue-bound node (INFRA-349) -----------------
#
# Before INFRA-349, ``set_state`` was the ONLY way a bound node's ``state``
# ever reached ``done`` once the issue itself was already done through
# some other path (a residual disposition, an operator's explicit
# completion, or a merge) -- exactly the production fixture's own
# duplicate-ownership gap. Now that ``graph_lifecycle.complete_bound_node_in``
# completes it automatically in the SAME transaction as the issue's own
# Done write, ``set_state`` on an issue-bound node is refused outright
# whenever it would disagree with the issue's own durable state, and
# stays the explicitly documented recovery path only for a node with NO
# issue binding.


def _bind(database: Database, *, node_id: str, issue_id: str, policy: str = "manual"):
    bind_node(
        database,
        node_id=node_id,
        execution_node=issue_node_id(issue_id),
        completion={"kind": policy},
        expected_revision=0,
        now=NOW,
    )


def test_set_state_refuses_done_while_the_bound_issue_is_not_done(
    database: Database,
) -> None:
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    seed_issue(database, "INFRA-280", state="queued")
    node_id = roadmap_node_id("ao-280")
    store.upsert_node(
        node_id=node_id, project_key=PROJECT, title="Bound", issue_id="INFRA-280"
    )
    _bind(database, node_id=node_id, issue_id="INFRA-280")

    with pytest.raises(ValueError, match="INFRA-280"):
        store.set_state(node_id, "done")

    row = database.execute(
        "SELECT state FROM work_nodes WHERE node_id=?", (node_id,)
    ).fetchone()
    assert row["state"] == "planned"


def test_set_state_refuses_a_disagreeing_state_once_the_bound_issue_is_done(
    database: Database,
) -> None:
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    seed_issue(database, "INFRA-280", state="done")
    node_id = roadmap_node_id("ao-280")
    store.upsert_node(
        node_id=node_id, project_key=PROJECT, title="Bound", issue_id="INFRA-280"
    )
    _bind(database, node_id=node_id, issue_id="INFRA-280")
    # Simulates the node already having reached ``done`` through
    # ``graph_lifecycle.complete_bound_node_in`` (bind refuses to rebind
    # an already-terminal node, so the state flip happens after binding,
    # exactly the order the real completion path itself follows).
    database.execute(
        "UPDATE work_nodes SET state='done' WHERE node_id=?", (node_id,)
    )

    with pytest.raises(ValueError, match="INFRA-280"):
        store.set_state(node_id, "blocked")

    row = database.execute(
        "SELECT state FROM work_nodes WHERE node_id=?", (node_id,)
    ).fetchone()
    assert row["state"] == "done"


def test_set_state_stays_available_for_a_node_with_no_issue_binding(
    database: Database,
) -> None:
    """A pure roadmap placeholder (no ``issue_id`` at all) is unaffected
    -- ``set_state`` remains its explicit, documented recovery path."""

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    node_id = roadmap_node_id("unbound")
    store.upsert_node(node_id=node_id, project_key=PROJECT, title="Unbound")

    store.set_state(node_id, "done")

    row = database.execute(
        "SELECT state FROM work_nodes WHERE node_id=?", (node_id,)
    ).fetchone()
    assert row["state"] == "done"


def test_set_state_allows_a_non_disagreeing_state_on_a_bound_node(
    database: Database,
) -> None:
    """A bound node not yet done, and a target state that is not
    ``done`` either, is never a disagreement -- ``set_state`` still
    writes it, exactly as before INFRA-349."""

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    seed_issue(database, "INFRA-280", state="in_development")
    node_id = roadmap_node_id("ao-280")
    store.upsert_node(
        node_id=node_id, project_key=PROJECT, title="Bound", issue_id="INFRA-280"
    )
    _bind(database, node_id=node_id, issue_id="INFRA-280")

    store.set_state(node_id, "blocked", reason="waiting on legal review")

    row = database.execute(
        "SELECT state, parked_reason FROM work_nodes WHERE node_id=?", (node_id,)
    ).fetchone()
    assert row["state"] == "blocked"
    assert row["parked_reason"] == "waiting on legal review"


class TestIssueDependencyReadiness:
    """INFRA-280: ``issue_dependency_readiness`` is the one derivation
    every reader that used to gate/rank on the persisted
    ``admitted_issues.dependency_ready`` column now calls instead --
    see ``queue.list_ranked``, ``project_driver._ranked_runnable``,
    ``cli._dispatch_idle_lead``, ``work_context.work_context``, and
    ``dashboard_sources.TaskProvider.idle_notes``. These tests cover
    the derivation itself, in isolation from any of those callers.
    """

    def test_an_issue_with_no_prerequisites_is_ready(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-40", state="queued")

        readiness = issue_dependency_readiness(database, PROJECT, now=NOW)

        assert readiness["INFRA-40"] == DependencyReadiness(ready=True, reason=None)

    def test_waiting_on_an_undone_prerequisite_issue(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-41", state="in_development")
        seed_issue(database, "INFRA-42", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_edge(
            from_node=issue_node_id("INFRA-41"),
            to_node=issue_node_id("INFRA-42"),
            project_key=PROJECT,
        )

        readiness = issue_dependency_readiness(database, PROJECT, now=NOW)

        assert readiness["INFRA-42"] == DependencyReadiness(
            ready=False, reason="waiting on issue:INFRA-41"
        )

        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'done' "
                "WHERE issue_id = 'INFRA-41'"
            )

        readiness = issue_dependency_readiness(database, PROJECT, now=NOW)
        assert readiness["INFRA-42"] == DependencyReadiness(ready=True, reason=None)

    def test_cycle_between_two_issues_is_never_ready(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-43", state="queued")
        seed_issue(database, "INFRA-44", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_edge(
            from_node=issue_node_id("INFRA-43"),
            to_node=issue_node_id("INFRA-44"),
            project_key=PROJECT,
        )
        store.upsert_edge(
            from_node=issue_node_id("INFRA-44"),
            to_node=issue_node_id("INFRA-43"),
            project_key=PROJECT,
        )

        readiness = issue_dependency_readiness(database, PROJECT, now=NOW)

        assert readiness["INFRA-43"].ready is False
        assert readiness["INFRA-43"].reason == "cycle with issue:INFRA-44"
        assert readiness["INFRA-44"].ready is False
        assert readiness["INFRA-44"].reason == "cycle with issue:INFRA-43"

    def test_unresolved_prerequisite_naming_a_missing_node(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-45", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        ghost = roadmap_node_id("ghost-45")
        store.upsert_edge(
            from_node=ghost, to_node=issue_node_id("INFRA-45"), project_key=PROJECT
        )

        readiness = issue_dependency_readiness(database, PROJECT, now=NOW)

        assert readiness["INFRA-45"] == DependencyReadiness(
            ready=False, reason=f"unresolved prerequisite {ghost}"
        )

    def test_the_persisted_column_is_never_consulted(
        self, database: Database
    ) -> None:
        """A queued issue's ``dependency_ready`` column is set OPPOSITE
        its derived value (the schema default, ``1``/ready) while a
        genuine unresolved prerequisite makes it not-ready -- proving
        the column plays no part in the derivation."""

        seed_issue(database, "INFRA-46", state="in_development")
        seed_issue(database, "INFRA-47", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_edge(
            from_node=issue_node_id("INFRA-46"),
            to_node=issue_node_id("INFRA-47"),
            project_key=PROJECT,
        )

        assert (
            database.scalar(
                "SELECT dependency_ready FROM admitted_issues "
                "WHERE issue_id = 'INFRA-47'"
            )
            == 1
        )
        readiness = issue_dependency_readiness(database, PROJECT, now=NOW)
        assert readiness["INFRA-47"].ready is False


class TestTransferredClaimProjectedBeforeOccupying:
    """INFRA-371 correction 34c0d70b (packet 3): ``transfer_resources``
    changes only ``work_node_bindings.claims_json``. Before this
    correction, ``build_graph``'s binding-group union
    (``project_work_graph.py``'s "mirror each group's combined claims"
    step) only mixed a binding's COMMITTED claim snapshot onto the
    group when its executor issue was already ``running``/``review``
    -- so a QUEUED destination that durably received an exclusive
    physical-worktree claim purely through a transfer exposed none of
    it to conflict detection until its own executor happened to start.
    A reserved or returned packet holding the identical physical
    checkout under a THIRD issue therefore never parked it, and it
    could be selected concurrently with that packet -- two writers on
    one physical checkout. These tests exercise the real
    ``transfer_resources``/``SubagentPackets`` entry points and read
    the result back through the real ``build_graph``/``graph_snapshot``/
    ``select_dispatch`` entry points, never a hand-built graph."""

    IDENTITY = text_worktree_identity("/tmp/infra371-p3-shared")
    SESSION_ID = "11111111-2222-4333-8444-555555555555"
    PACKET_ID = "packet-p3-conflict"

    def _scope_hash(self) -> str:
        # Both roadmap nodes below share the identical declared scope
        # (no issue_id/deliverable/owner_role, authorized, no declared
        # claims) -- one hash covers both bindings so neither reads as
        # "scope changed" (stale) and masks the worktree-conflict
        # reason this test targets with an unrelated one.
        return scope_hash(
            {
                "project_key": PROJECT,
                "issue_id": None,
                "deliverable": None,
                "authorized": 1,
                "optional": 0,
                "owner_role": None,
                "claims_json": "[]",
            }
        )

    def _seed_transferred_worktree_scenario(self, database: Database) -> None:
        """A SOURCE roadmap binding durably holds the shared physical
        worktree identity (a direct INSERT of an already-typed claim,
        the same committed-claim seeding shape this file's own
        ``test_two_leases_and_two_bound_aliases_produce_a_pinned_claim_
        sequence`` already uses); a DESTINATION roadmap binding under a
        DIFFERENT, still-queued issue starts with NO declared claims at
        all. The real ``transfer_resources`` entry point then moves the
        identity from source to destination -- writing only
        ``work_node_bindings.claims_json``, never either roadmap node's
        own declared ``work_nodes.claims_json`` -- exactly the shape
        packet 3's evidence names."""

        seed_issue(database, "INFRA-P3-SRC", state="queued")
        seed_issue(database, "INFRA-P3-DST", state="queued")
        scope = self._scope_hash()

        with database.transaction() as connection:
            for node_id, _issue_id in (
                ("roadmap:p3-src", "INFRA-P3-SRC"),
                ("roadmap:p3-dst", "INFRA-P3-DST"),
            ):
                connection.execute(
                    "INSERT INTO work_nodes(node_id, schema_version, "
                    "project_key, kind, issue_id, title, deliverable, "
                    "authorized, optional, state, owner_role, "
                    "claims_json, parked_reason, created_at, "
                    "updated_at) VALUES "
                    "(?, 1, ?, 'roadmap', NULL, ?, NULL, 1, 0, "
                    "'planned', NULL, '[]', NULL, ?, ?)",
                    (node_id, PROJECT, node_id, NOW.isoformat(), NOW.isoformat()),
                )
            connection.execute(
                "INSERT INTO work_node_bindings(node_id, execution_node, "
                "completion_json, revision, updated_at, scope_hash, "
                "claims_json) VALUES (?, ?, ?, 1, ?, ?, ?)",
                (
                    "roadmap:p3-src",
                    issue_node_id("INFRA-P3-SRC"),
                    json.dumps({"kind": "manual"}),
                    NOW.isoformat(),
                    scope,
                    json.dumps([self.IDENTITY]),
                ),
            )
            connection.execute(
                "INSERT INTO work_node_bindings(node_id, execution_node, "
                "completion_json, revision, updated_at, scope_hash, "
                "claims_json) VALUES (?, ?, ?, 1, ?, ?, ?)",
                (
                    "roadmap:p3-dst",
                    issue_node_id("INFRA-P3-DST"),
                    json.dumps({"kind": "manual"}),
                    NOW.isoformat(),
                    scope,
                    json.dumps([]),
                ),
            )

        receipt = transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:p3-src",
            destination_node="roadmap:p3-dst",
            resources=[self.IDENTITY],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner=issue_node_id("INFRA-P3-SRC"),
            by="lead",
            now=NOW,
        )
        assert receipt.replayed is False

    def _create_conflicting_packet(self, database: Database) -> SubagentPackets:
        """A real ``SubagentPackets`` service (the ``worktree_identity``
        seam injected exactly like every other test in this file,
        never touching the filesystem) that mints a packet naming the
        SAME physical checkout the destination binding above just
        received -- under a THIRD issue, never the source's or the
        destination's own."""

        seed_issue(database, "INFRA-P3-OTHER", state="in_development")
        seed_cell(database, cell_id="cell-p3", session_id=self.SESSION_ID)
        packets = SubagentPackets(
            database,
            events=EventStore(database),
            now=lambda: NOW,
            changed_paths=lambda worktree: frozenset(),
            ids=lambda: self.PACKET_ID,
            worktree_identity=text_worktree_identity,
        )
        packets.create(
            issue_id="INFRA-P3-OTHER",
            project_key=PROJECT,
            cell_id="cell-p3",
            session_id=self.SESSION_ID,
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=("src/p3.py",),
            worktree="/tmp/infra371-p3-shared",
            red_test="tests/test_p3.py::test_red",
            verification=("uv run pytest tests/test_p3.py -q",),
            invariants="never touch anything else",
            resource_note="single worker",
        )
        return packets

    def test_reserved_packet_parks_the_destination_and_it_is_never_selected(
        self, database: Database
    ) -> None:
        self._seed_transferred_worktree_scenario(database)
        packets = self._create_conflicting_packet(database)
        packets.reserve(
            self.PACKET_ID, session_id=self.SESSION_ID, tool_use_id="tool-p3-1"
        )

        graph, selection = graph_snapshot(database, PROJECT, now=NOW, slot_limit=6)

        dst = next(n for n in graph.nodes if n.node_id == "roadmap:p3-dst")
        assert dst.dispatch_eligible is False
        assert dst.parked_reason == (
            f"worktree conflict with running packet {self.PACKET_ID[:8]}"
        )
        assert "roadmap:p3-dst" not in graph.eligible
        assert "roadmap:p3-dst" not in selection.selected

    @pytest.mark.parametrize("terminal_outcome", ["accepted", "rejected", "failed"])
    def test_settlement_releases_the_hold_exactly_once(
        self, database: Database, terminal_outcome: str
    ) -> None:
        self._seed_transferred_worktree_scenario(database)
        packets = self._create_conflicting_packet(database)
        packets.reserve(
            self.PACKET_ID, session_id=self.SESSION_ID, tool_use_id="tool-p3-1"
        )

        # Reserved: the destination is parked (proven above); moving
        # straight to a "failed" settlement exercises that same
        # reserved-holder path without an intervening "returned" state.
        if terminal_outcome == "failed":
            packets.settle(
                self.PACKET_ID, outcome="failed", tool_use_id="tool-p3-1"
            )
        else:
            packets.settle(
                self.PACKET_ID, outcome="completed", tool_use_id="tool-p3-1"
            )
            # Returned: Sol correction (INFRA-338 packet 1) -- a
            # returned packet still HOLDS its claim until settlement,
            # so the destination must still be parked here, exactly as
            # it was while reserved.
            graph, selection = graph_snapshot(
                database, PROJECT, now=NOW, slot_limit=6
            )
            dst = next(n for n in graph.nodes if n.node_id == "roadmap:p3-dst")
            assert dst.dispatch_eligible is False
            assert "worktree conflict" in (dst.parked_reason or "")
            assert "roadmap:p3-dst" not in selection.selected

            if terminal_outcome == "accepted":
                packets.accept(self.PACKET_ID, evidence={"note": "clean"})
            else:
                packets.reject(self.PACKET_ID, reason="no longer needed")

        # Settled (accepted/rejected/failed): the hold is released --
        # the destination becomes eligible, with no stale parked
        # reason left over, and reading the snapshot again does not
        # toggle it back (the release happens exactly once).
        graph, selection = graph_snapshot(database, PROJECT, now=NOW, slot_limit=6)
        dst = next(n for n in graph.nodes if n.node_id == "roadmap:p3-dst")
        assert dst.dispatch_eligible is True
        assert dst.parked_reason is None
        assert "roadmap:p3-dst" in graph.eligible

        graph_again, _selection_again = graph_snapshot(
            database, PROJECT, now=NOW, slot_limit=6
        )
        dst_again = next(
            n for n in graph_again.nodes if n.node_id == "roadmap:p3-dst"
        )
        assert dst_again.dispatch_eligible is True
        assert dst_again.parked_reason is None

    def test_overlapping_file_scope_across_isolated_worktrees_still_concurrent(
        self, database: Database
    ) -> None:
        """Retained success coverage (required by packet 3's own
        acceptance criteria): a transfer of ``file:`` scope alone --
        never an exclusive kind -- between two bindings must never
        park either against an unrelated reserved packet naming the
        identical file from its OWN isolated worktree; ``file:`` scope
        is shareable, only an exclusive claim (a worktree identity)
        is not."""

        seed_issue(database, "INFRA-P3-FILE-SRC", state="queued")
        seed_issue(database, "INFRA-P3-FILE-DST", state="queued")
        seed_issue(database, "INFRA-P3-FILE-OTHER", state="in_development")
        scope = self._scope_hash()

        with database.transaction() as connection:
            for node_id, issue_id, claims in (
                ("roadmap:p3-file-src", "INFRA-P3-FILE-SRC", ["file:shared.py"]),
                ("roadmap:p3-file-dst", "INFRA-P3-FILE-DST", []),
            ):
                connection.execute(
                    "INSERT INTO work_nodes(node_id, schema_version, "
                    "project_key, kind, issue_id, title, deliverable, "
                    "authorized, optional, state, owner_role, "
                    "claims_json, parked_reason, created_at, "
                    "updated_at) VALUES "
                    "(?, 1, ?, 'roadmap', NULL, ?, NULL, 1, 0, "
                    "'planned', NULL, '[]', NULL, ?, ?)",
                    (node_id, PROJECT, node_id, NOW.isoformat(), NOW.isoformat()),
                )
                connection.execute(
                    "INSERT INTO work_node_bindings(node_id, "
                    "execution_node, completion_json, revision, "
                    "updated_at, scope_hash, claims_json) VALUES "
                    "(?, ?, ?, 1, ?, ?, ?)",
                    (
                        node_id,
                        issue_node_id(issue_id),
                        json.dumps({"kind": "manual"}),
                        NOW.isoformat(),
                        scope,
                        json.dumps(claims),
                    ),
                )

        receipt = transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:p3-file-src",
            destination_node="roadmap:p3-file-dst",
            resources=["file:shared.py"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner=issue_node_id("INFRA-P3-FILE-SRC"),
            by="lead",
            now=NOW,
        )
        assert receipt.replayed is False

        seed_cell(database, cell_id="cell-p3-file", session_id=self.SESSION_ID)
        packets = SubagentPackets(
            database,
            events=EventStore(database),
            now=lambda: NOW,
            changed_paths=lambda worktree: frozenset(),
            ids=lambda: "packet-p3-file-other",
            worktree_identity=text_worktree_identity,
        )
        packets.create(
            issue_id="INFRA-P3-FILE-OTHER",
            project_key=PROJECT,
            cell_id="cell-p3-file",
            session_id=self.SESSION_ID,
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=("shared.py",),
            worktree="/tmp/infra371-p3-file-other-lane",
            red_test="tests/test_p3.py::test_red",
            verification=("uv run pytest tests/test_p3.py -q",),
            invariants="never touch anything else",
            resource_note="single worker",
        )
        packets.reserve(
            "packet-p3-file-other",
            session_id=self.SESSION_ID,
            tool_use_id="tool-p3-file-1",
        )

        graph, selection = graph_snapshot(database, PROJECT, now=NOW, slot_limit=6)
        dst = next(n for n in graph.nodes if n.node_id == "roadmap:p3-file-dst")
        assert dst.dispatch_eligible is True
        assert dst.parked_reason is None
        assert "roadmap:p3-file-dst" in selection.selected


# ---------------------------------------------------------------------------
# INFRA-313 (slice B): a reviewer return is graph-visible rework
# ---------------------------------------------------------------------------


def deliver_rework(
    database: Database,
    tmp_path: Path,
    *,
    issue_id: str = "INFRA-1",
    issue_state: str = "in_development",
    correction_id: str = "corr-1",
    seed: bool = True,
    source: str = "codex_review",
    reviewed_sha: str = "a" * 40,
) -> str:
    """Drive the PRODUCTION delivery -- ``LeadCorrectionOutbox.deliver``
    (the same ``deliver_in`` every corrections_required verdict runs) --
    against a seeded in-development issue, active development cell and
    a live lease at a real directory. Returns the lane path. ``seed=False``
    (INFRA-313 slice C) delivers a FURTHER correction for an issue the
    first call already seeded -- from a different ``source``/``reviewed_sha``,
    since the outbox dedups a pending correction of the same shape."""

    from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
    from hermes_orchestrator.verdicts import CorrectionPacket

    lane = tmp_path / f"lane-{issue_id.lower()}"
    lane.mkdir(exist_ok=True)
    if seed:
        seed_issue(database, issue_id, state=issue_state)
        with database.transaction() as connection:
            _seed_rework_lane(connection, issue_id, str(lane))
    outbox = LeadCorrectionOutbox(
        database=database,
        events=EventStore(database),
        project_for_issue=lambda _issue: PROJECT,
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


def _seed_rework_lane(
    connection: sqlite3.Connection, issue_id: str, lane: str
) -> None:
    """The active development cell and the issue's live lease (typed
    identity from the lane path text) a rework packet is planned on."""

    connection.execute(
        "INSERT OR IGNORE INTO project_cells(cell_id, project_key, state, "
        "profile_alias, session_id, lane_role, created_at, updated_at) "
        "VALUES ('cell-1', ?, 'active', 'max-a', 'session-1', "
        "'development', ?, ?)",
        (PROJECT, NOW.isoformat(), NOW.isoformat()),
    )
    connection.execute(
        "INSERT INTO worktree_leases("
        "lease_id, project_key, issue_id, repo_path, path, branch, "
        "remote, state, acquired_at, updated_at, worktree_identity) "
        "VALUES (?, ?, ?, '/repo', ?, 'feature/x', 'origin', 'active', "
        "?, ?, ?)",
        (
            f"lease-{issue_id}",
            PROJECT,
            issue_id,
            lane,
            NOW.isoformat(),
            NOW.isoformat(),
            text_worktree_identity(lane),
        ),
    )


class TestReworkPackets:
    """INFRA-313 (slice B): after a reviewer return, the correction's
    rework is a ``planned`` packet under the issue -- ``build_graph``
    derives it like any other planned packet (a node under the running
    issue, never dispatch-eligible while parked, obsolete once the issue
    is terminal), ``select_dispatch`` reads it from ``graph.eligible``
    and every read is a pure function of durable rows."""

    def test_a_reviewer_return_is_a_visible_packet_node_under_its_issue(
        self, database: Database, tmp_path: Path
    ) -> None:
        deliver_rework(database, tmp_path)

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node_id = packet_node_id("rework:corr-1")
        node = next(n for n in graph.nodes if n.node_id == node_id)
        assert node.kind == "packet"
        assert node.issue_id == "INFRA-1"
        assert node.state == "ready"
        # The issue itself is running (in_development) and never eligible
        # -- the rework packet is the ONLY graph node describing the
        # outstanding return; INFRA-313 slice C: it is the parent's own
        # continuation, so with a free slot it is eligible (see
        # ``TestReworkContinuation``), never hidden.
        issue = next(n for n in graph.nodes if n.node_id == issue_node_id("INFRA-1"))
        assert issue.state == "running"
        assert issue.dispatch_eligible is False
        assert node.dispatch_eligible is True
        assert node.parked_reason is None
        parent = database.execute(
            "SELECT 1 FROM work_edges WHERE from_node = ? AND to_node = ? "
            "AND kind = 'parent'",
            (node_id, issue_node_id("INFRA-1")),
        ).fetchone()
        assert parent is not None

    def test_the_rework_packet_waits_for_its_parent_until_the_return_lands(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The delivery runs in the verdict's settlement transaction,
        BEFORE ``return_corrections_to_lead`` moves the issue from
        ``review`` back to ``in_development``: in between the packet is
        parked on its parent's activation, exactly like any planned
        packet of a not-yet-running issue."""

        deliver_rework(database, tmp_path, issue_state="review")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(
            n for n in graph.nodes if n.node_id == packet_node_id("rework:corr-1")
        )
        assert node.parked_reason == (
            "waiting for parent issue INFRA-1 activation (currently review)"
        )
        assert node.dispatch_eligible is False

    def test_the_rework_packet_is_obsolete_once_the_issue_is_terminal(
        self, database: Database, tmp_path: Path
    ) -> None:
        deliver_rework(database, tmp_path)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
                ("INFRA-1",),
            )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(
            n for n in graph.nodes if n.node_id == packet_node_id("rework:corr-1")
        )
        assert node.state == "cancelled"
        assert node.parked_reason == "obsolete: issue INFRA-1 is done"
        assert packet_node_id("rework:corr-1") not in graph.eligible

    def test_a_retired_rework_packet_leaves_the_graph_selection(
        self, database: Database, tmp_path: Path
    ) -> None:
        from hermes_orchestrator.lead_outbox import retire_rework_packets_for_issue_in

        deliver_rework(database, tmp_path)
        with database.transaction() as connection:
            retired = retire_rework_packets_for_issue_in(
                connection,
                EventStore(database),
                project_key=PROJECT,
                issue_id="INFRA-1",
                now=NOW,
                reason="issue INFRA-1 completed",
            )
        assert retired == ("rework:corr-1",)

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(
            n for n in graph.nodes if n.node_id == packet_node_id("rework:corr-1")
        )
        assert node.state == "cancelled"
        assert node.parked_reason == "cancelled"

    def test_the_rework_packet_survives_a_reopen_byte_for_byte(
        self, database: Database, tmp_path: Path
    ) -> None:
        deliver_rework(database, tmp_path)
        before = build_graph(database, PROJECT, now=NOW, slot_limit=6).as_dict()

        reopened = Database.open(tmp_path / "state.db")
        try:
            after = build_graph(reopened, PROJECT, now=NOW, slot_limit=6).as_dict()
        finally:
            reopened.close()

        assert after == before
        assert any(
            node["node_id"] == packet_node_id("rework:corr-1")
            for node in after["nodes"]
        )


# ---------------------------------------------------------------------------
# INFRA-313 (slice C): the rework packet is the parent's own continuation
# ---------------------------------------------------------------------------


def _rework_node(graph, correction_id: str = "corr-1"):
    node_id = packet_node_id(f"rework:{correction_id}")
    return next(n for n in graph.nodes if n.node_id == node_id)


def _stored_identity(database: Database, packet_id: str) -> str:
    return str(
        database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
            (packet_id,),
        ).fetchone()["worktree_identity"]
    )


class TestReworkContinuation:
    """INFRA-313 (slice C). A reviewer-return rework packet is, by
    construction, the parent issue's OWN continuation: id ``rework:``,
    note ``correction_rework:``, worktree IS the parent's live lease,
    and no other packet of the issue occupies that lane
    (``continuation_lane_identity`` + ``_lane_occupant``). For it the
    INFRA-371 parent-lane rule is SATISFIED, so it reaches the capacity
    branch and ``graph.eligible``; every ordinary check still applies.
    Every read here is ``build_graph``/``graph_snapshot``/
    ``select_dispatch`` over rows the PRODUCTION delivery wrote."""

    def test_with_a_free_slot_the_lane_rework_packet_is_eligible_and_selected(
        self, database: Database, tmp_path: Path
    ) -> None:
        deliver_rework(database, tmp_path)
        # The delivery bound the packet to the lane's OWN identity -- the
        # continuation leg "worktree IS the parent's live lease" is a
        # typed-identity equality, never path text.
        lease_identity = database.execute(
            "SELECT worktree_identity FROM worktree_leases WHERE issue_id = ?",
            ("INFRA-1",),
        ).fetchone()["worktree_identity"]
        assert _stored_identity(database, "rework:corr-1") == lease_identity

        graph, selection = graph_snapshot(database, PROJECT, now=NOW, slot_limit=6)

        node = _rework_node(graph)
        assert graph.active_worker_count == 0
        assert node.parked_reason is None
        assert node.dispatch_eligible is True
        assert node.node_id in graph.eligible
        assert node.node_id in selection.selected
        assert node.node_id in select_dispatch(graph).selected
        # The parent still holds its lane against every OTHER node.
        issue = next(n for n in graph.nodes if n.node_id == issue_node_id("INFRA-1"))
        assert issue.state == "running" and lease_identity in issue.claims

    def test_with_every_slot_occupied_the_lane_rework_packet_is_parked_on_capacity(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Replaces slice B's pin of the parent-lane park: the
        continuation now reaches the capacity branch, so at the cap it
        is VISIBLE waiting work with the same typed reason every other
        planned packet carries -- never a cross-executor conflict."""

        deliver_rework(database, tmp_path)
        seed_started_execution(database, child_id="busy", tool_use_id="tool-busy")

        graph, selection = graph_snapshot(database, PROJECT, now=NOW, slot_limit=1)

        node = _rework_node(graph)
        assert graph.active_worker_count == 1
        assert node.parked_reason == "child slots exhausted (1/1)"
        assert node.dispatch_eligible is False
        assert node.node_id not in graph.eligible
        assert node.node_id not in selection.selected

    def test_a_second_rework_packet_is_parked_lane_busy_behind_the_reserved_one(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Two corrections on one issue plan two rework packets on the
        one lane. Once the first is RESERVED (the production ledger
        CAS), the second is parked typed ``lane busy with packet
        rework:corr-1`` -- visible waiting work of its own issue, never
        a ``worktree conflict``; it is eligible again once the first
        settles."""

        deliver_rework(database, tmp_path)
        deliver_rework(
            database,
            tmp_path,
            correction_id="corr-2",
            seed=False,
            source="ci_failure",
            reviewed_sha="b" * 40,
        )
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        both = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        assert _rework_node(both, "corr-1").dispatch_eligible is True
        assert _rework_node(both, "corr-2").dispatch_eligible is True
        # Two continuations on one lane: selection takes exactly one.
        selected = select_dispatch(both).selected
        rework_nodes = {
            packet_node_id("rework:corr-1"),
            packet_node_id("rework:corr-2"),
        }
        assert len(rework_nodes & set(selected)) == 1

        packets.reserve("rework:corr-1", session_id="session-1", tool_use_id="tool-1")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        first = _rework_node(graph, "corr-1")
        second = _rework_node(graph, "corr-2")
        assert first.state == "running" and first.parked_reason is None
        assert second.parked_reason == "lane busy with packet rework:corr-1"
        assert second.dispatch_eligible is False
        assert second.node_id not in graph.eligible
        assert second.node_id not in select_dispatch(graph).selected

        packets.reject("rework:corr-1", reason="superseded")
        freed = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        assert _rework_node(freed, "corr-2").dispatch_eligible is True
        assert _rework_node(freed, "corr-2").parked_reason is None

    def test_a_live_child_execution_bound_to_a_lane_packet_keeps_the_lane_busy(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The second occupancy source: a packet of the issue whose ledger
        state has already moved on (accepted) but whose ``lead_children``
        execution -- joined by session and ``tool_use_id`` exactly as
        ``active_workers`` pairs them -- is still live."""

        lane = deliver_rework(database, tmp_path)
        seed_packet(
            database,
            "earlier",
            issue_id="INFRA-1",
            state="accepted",
            worktree=lane,
            tool_use_id="tool-earlier",
        )
        assert _rework_node(
            build_graph(database, PROJECT, now=NOW, slot_limit=6)
        ).dispatch_eligible is True

        seed_started_execution(
            database, child_id="earlier-child", tool_use_id="tool-earlier"
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = _rework_node(graph)
        assert node.parked_reason == "lane busy with packet earlier"
        assert node.node_id not in graph.eligible

    def test_an_ordinary_child_packet_on_the_parents_lane_is_a_cross_executor_conflict(
        self, database: Database, tmp_path: Path
    ) -> None:
        """INFRA-371's rule is untouched for an ORDINARY child packet on
        its parent's live lease, whichever continuation leg it lacks:
        an ordinary id, or a ``rework:`` id without the rework note."""

        lane = deliver_rework(database, tmp_path)
        seed_packet(
            database,
            "ordinary",
            issue_id="INFRA-1",
            state="planned",
            worktree=lane,
            allowed_files=["src/child.py"],
        )
        seed_packet(
            database,
            "rework:hand-made",
            issue_id="INFRA-1",
            state="planned",
            worktree=lane,
            allowed_files=["src/other.py"],
            resource_note="single worker",
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        expected = "worktree conflict with running node issue:INFRA-1"
        for packet_id in ("ordinary", "rework:hand-made"):
            node_id = packet_node_id(packet_id)
            node = next(n for n in graph.nodes if n.node_id == node_id)
            assert node.parked_reason == expected, packet_id
            assert node.dispatch_eligible is False
        assert _rework_node(graph).dispatch_eligible is True

    def test_a_rework_packet_off_the_issue_lane_is_an_ordinary_packet(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The third leg: a ``rework:`` packet carrying the rework note
        but planned against ANOTHER issue's live lane is ordinary -- it
        conflicts with that running issue exactly like any child would."""

        deliver_rework(database, tmp_path)
        seed_issue(database, "INFRA-2", state="in_development")
        seed_lease(database, "INFRA-2")  # /repo/lane
        seed_packet(
            database,
            "rework:elsewhere",
            issue_id="INFRA-1",
            state="planned",
            worktree="/repo/lane",
            resource_note="correction_rework: correction elsewhere",
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(
            n for n in graph.nodes if n.node_id == packet_node_id("rework:elsewhere")
        )
        assert node.parked_reason == "worktree conflict with running node issue:INFRA-2"
        assert node.dispatch_eligible is False
        assert _rework_node(graph).dispatch_eligible is True

    def test_a_rework_shaped_packet_naming_no_real_correction_is_ordinary(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Defense-in-depth: a packet with every OTHER continuation marker
        (``rework:`` id, ``correction_rework:`` note, worktree IS the
        parent's own live lease) is still an ORDINARY packet -- never a
        new refusal type -- when the correction its id embeds names no
        ``lead_corrections`` row at all. Only ``plan_rework_packet_in``
        mints this shape today, always against a correction it just
        inserted; a hand-seeded row with a fabricated correction id must
        fall through to INFRA-371's ordinary parent-lane rule exactly
        like any other child on the parent's checkout, while the GENUINE
        continuation (``corr-1``, from ``deliver_rework``) is unaffected."""

        lane = deliver_rework(database, tmp_path)
        seed_packet(
            database,
            "rework:not-a-correction",
            issue_id="INFRA-1",
            state="planned",
            worktree=lane,
            allowed_files=["src/other.py"],
            resource_note="correction_rework: correction not-a-correction",
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(
            n
            for n in graph.nodes
            if n.node_id == packet_node_id("rework:not-a-correction")
        )
        assert node.parked_reason == "worktree conflict with running node issue:INFRA-1"
        assert node.dispatch_eligible is False
        assert _rework_node(graph).dispatch_eligible is True

    def test_a_rework_packet_naming_another_issues_correction_is_ordinary(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The fourth leg checks the correction's OWN issue, not merely
        that a row with the right id exists somewhere: a real, LIVE
        ``lead_corrections`` row filed under a DIFFERENT issue does not
        make a packet the parent's continuation, even when that packet
        sits on the parent's own lane with every other marker."""

        lane = deliver_rework(database, tmp_path)
        seed_issue(database, "INFRA-2", state="in_development")
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_corrections("
                "correction_id, project_key, issue_id, source, repository, "
                "branch, pr_number, reviewed_sha, packets_json, state, "
                "created_at, acknowledged_at) "
                "VALUES ('corr-foreign', ?, 'INFRA-2', 'codex_review', "
                "'j-paterson/demo', 'feature/x', 14, ?, '[]', 'pending', "
                "?, NULL)",
                (PROJECT, "c" * 40, NOW.isoformat()),
            )
        seed_packet(
            database,
            "rework:corr-foreign",
            issue_id="INFRA-1",
            state="planned",
            worktree=lane,
            allowed_files=["src/other.py"],
            resource_note="correction_rework: correction corr-foreign",
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(
            n for n in graph.nodes if n.node_id == packet_node_id("rework:corr-foreign")
        )
        assert node.parked_reason == "worktree conflict with running node issue:INFRA-1"
        assert node.dispatch_eligible is False
        assert _rework_node(graph).dispatch_eligible is True

    def test_the_continuation_verdict_survives_a_reopen_byte_for_byte(
        self, database: Database, tmp_path: Path
    ) -> None:
        deliver_rework(database, tmp_path)
        deliver_rework(
            database,
            tmp_path,
            correction_id="corr-2",
            seed=False,
            source="ci_failure",
            reviewed_sha="b" * 40,
        )
        SubagentPackets(database, events=EventStore(database), now=lambda: NOW).reserve(
            "rework:corr-1", session_id="session-1", tool_use_id="tool-1"
        )
        before = build_graph(database, PROJECT, now=NOW, slot_limit=6).as_dict()

        reopened = Database.open(tmp_path / "state.db")
        try:
            after = build_graph(reopened, PROJECT, now=NOW, slot_limit=6).as_dict()
        finally:
            reopened.close()

        assert after == before


# -- INFRA-410: a durable project pause is a distinct graph fact ----------


PAUSE_NOW = datetime(2026, 9, 20, 8, 30, 0, tzinfo=UTC)
PAUSE_REASON = "operator wind-down for usage limits"
PAUSE_ACTOR = "operator:jesse"
PAUSE_SENTENCE = (
    f"paused ({PAUSE_REASON}, requested by {PAUSE_ACTOR} "
    f"at {PAUSE_NOW.isoformat()})"
)


def pause_project(
    database: Database,
    *,
    project_key: str = PROJECT,
    reason: str = PAUSE_REASON,
    actor: str = PAUSE_ACTOR,
) -> ProjectPause:
    """Pause through the SAME durable writer the operator ``pause``
    intent uses (``cli.pause_project`` -> ``ProjectPauses.pause``) --
    never a hand-written ``project_pauses`` INSERT, so these tests
    prove the row the real command produces."""

    return ProjectPauses(
        database, events=EventStore(database), now=lambda: PAUSE_NOW
    ).pause(project_key, reason=reason, actor=actor)


def resume_project(
    database: Database, *, project_key: str = PROJECT
) -> ProjectPause | None:
    return ProjectPauses(
        database, events=EventStore(database), now=lambda: PAUSE_NOW
    ).resume(project_key, actor=PAUSE_ACTOR)


class TestDurableProjectPause:
    """INFRA-410: a project an operator deliberately wound down must
    read differently from one that is merely idle, stuck, or out of
    work -- in the graph every read surface derives from, at the same
    cut, with the reason, the requester and the instant."""

    def test_an_idle_project_carries_no_pause_and_still_dispatches(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")

        graph, selection = graph_snapshot(
            database, PROJECT, now=NOW, slot_limit=6
        )

        assert graph.pause is None
        assert graph.as_dict()["pause"] is None
        assert graph.eligible == (issue_node_id("INFRA-1"),)
        assert selection.selected == (issue_node_id("INFRA-1"),)
        assert selection.wait_reason is None

    def test_a_paused_project_reports_the_pause_and_dispatches_nothing(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        seed_issue(database, "INFRA-2", state="queued", priority=2)
        pause = pause_project(database)

        graph, selection = graph_snapshot(
            database, PROJECT, now=NOW, slot_limit=6
        )

        # The pause itself, whole, at this snapshot's own cut.
        assert graph.pause == pause
        assert graph.as_dict()["pause"] == {
            "project_key": PROJECT,
            "reason": PAUSE_REASON,
            "actor": PAUSE_ACTOR,
            "paused_at": PAUSE_NOW.isoformat(),
        }
        # Nothing is dispatchable and nothing is selected -- the graph
        # now agrees with the planner that already refuses this project.
        assert graph.eligible == ()
        assert [node.node_id for node in graph.nodes if node.dispatch_eligible] == []
        assert selection.selected == ()
        # ... and says so as a PAUSE, never as "no work" or a generic
        # "not dispatchable".
        assert selection.wait_reason == PAUSE_SENTENCE
        assert PAUSE_REASON in selection.wait_reason
        assert PAUSE_ACTOR in selection.wait_reason
        assert PAUSE_NOW.isoformat() in selection.wait_reason
        # The work is still READY -- a paused project is not an empty
        # one, and must never read as "no dependency-ready work".
        assert set(graph.ready) == {
            issue_node_id("INFRA-1"),
            issue_node_id("INFRA-2"),
        }
        assert "no dependency-ready work" not in selection.wait_reason
        for node_id in graph.ready:
            node = next(n for n in graph.nodes if n.node_id == node_id)
            assert node.parked_reason == PAUSE_SENTENCE

    def test_resuming_returns_the_project_to_ordinary_idle(
        self, database: Database, tmp_path: Path
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        pause_project(database)
        paused_graph, _ = graph_snapshot(database, PROJECT, now=NOW, slot_limit=6)
        assert paused_graph.pause is not None

        resume_project(database)

        graph, selection = graph_snapshot(
            database, PROJECT, now=NOW, slot_limit=6
        )
        assert graph.pause is None
        assert graph.eligible == (issue_node_id("INFRA-1"),)
        assert selection.selected == (issue_node_id("INFRA-1"),)
        assert selection.wait_reason is None
        # Byte-identical to a project that was never paused at all: the
        # pause leaves no residue in the graph once it is cleared.
        never_paused = Database.open(tmp_path / "never-paused.db")
        try:
            seed_issue(never_paused, "INFRA-1", state="queued")
            baseline = build_graph(never_paused, PROJECT, now=NOW, slot_limit=6)
        finally:
            never_paused.close()
        assert graph.as_dict() == baseline.as_dict()

    def test_a_pause_never_masks_a_node_s_own_parked_reason(
        self, database: Database
    ) -> None:
        """The pause is applied at the assembly boundary, so a node
        parked for its OWN defect keeps saying so -- an operator
        resuming the project still sees what else is wrong."""

        seed_issue(database, "INFRA-1", state="queued")
        seed_issue(database, "INFRA-2", state="queued")
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'prerequisite', ?)",
                (
                    issue_node_id("INFRA-1"),
                    issue_node_id("INFRA-2"),
                    PROJECT,
                    NOW.isoformat(),
                ),
            )
        before = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        dependent = next(
            n for n in before.nodes if n.node_id == issue_node_id("INFRA-2")
        )
        assert dependent.parked_reason == f"waiting on {issue_node_id('INFRA-1')}"

        pause_project(database)

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        after = {node.node_id: node.parked_reason for node in graph.nodes}
        # Its own prerequisite reason, unchanged.
        assert after[issue_node_id("INFRA-2")] == (
            f"waiting on {issue_node_id('INFRA-1')}"
        )
        # The otherwise-dispatchable one now names the pause.
        assert after[issue_node_id("INFRA-1")] == PAUSE_SENTENCE
        assert graph.eligible == ()

    def test_a_pause_adds_no_new_gate_to_review_readiness(
        self, database: Database
    ) -> None:
        """The pause holds DISPATCH, which is the gate it already had.
        It must not silently become a review gate as well -- a review
        of work already running is still permitted."""

        seed_issue(database, "INFRA-1", state="in_development")
        permitted_before = review_readiness(
            database, project_key=PROJECT, issue_id="INFRA-1", now=NOW
        )
        assert permitted_before.permitted is True

        pause_project(database)

        assert (
            review_readiness(
                database, project_key=PROJECT, issue_id="INFRA-1", now=NOW
            )
            == permitted_before
        )

    def test_running_work_keeps_running_through_a_pause(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        pause_project(database)

        graph, selection = graph_snapshot(
            database, PROJECT, now=NOW, slot_limit=6
        )

        running = next(
            n for n in graph.nodes if n.node_id == issue_node_id("INFRA-1")
        )
        assert running.state == "running"
        assert graph.running == (issue_node_id("INFRA-1"),)
        # A running node carries no parked reason (the invariant
        # ``scheduler._dispatch_wait_reason`` reads), and the pause is
        # still the project-level answer.
        assert running.parked_reason is None
        assert selection.wait_reason == PAUSE_SENTENCE

    def test_only_the_paused_project_is_held(self, database: Database) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        seed_issue(database, "OTHER-1", state="queued", project_key="other")
        pause_project(database)

        held, held_selection = graph_snapshot(
            database, PROJECT, now=NOW, slot_limit=6
        )
        other, other_selection = graph_snapshot(
            database, "other", now=NOW, slot_limit=6
        )

        assert held.pause is not None
        assert held_selection.selected == ()
        assert other.pause is None
        assert other_selection.selected == (issue_node_id("OTHER-1"),)

    def test_the_pause_survives_a_reopen_byte_for_byte(
        self, database: Database, tmp_path: Path
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        pause_project(database)
        before = build_graph(database, PROJECT, now=NOW, slot_limit=6).as_dict()

        reopened = Database.open(tmp_path / "state.db")
        try:
            after = build_graph(reopened, PROJECT, now=NOW, slot_limit=6).as_dict()
        finally:
            reopened.close()

        assert after == before
        assert before["pause"]["reason"] == PAUSE_REASON


def _park_on_decision(
    database: Database, *, issue_id: str, project_key: str = PROJECT
) -> str:
    """Raise ONE pending product decision on ``issue_id`` through the
    production writer (``OperatorDecisions.raise_request``, the same
    entry point ``decision_requests.request_product_decision`` uses) so
    these tests prove the row the real command produces."""

    decision, _created = OperatorDecisions(database).raise_request(
        DecisionRequest(
            issue_id=issue_id,
            project_key=project_key,
            cell_id="cell-1",
            session_id="11111111-1111-4111-8111-111111111111",
            requesting_role="builder",
            question="Which flow ships?",
            authority_reason="a product decision exceeds seat authority",
            facts=(),
            options=(
                DecisionOption(label="one", tradeoffs="one"),
                DecisionOption(label="two", tradeoffs="two"),
            ),
            recommendation="one",
            delay_impact=f"{issue_id} stays parked until answered",
            paused_scope=issue_id,
            category=PRODUCT_DECISION_CATEGORY,
        )
    )
    return decision.decision_id


class TestPendingDecisionPark:
    """INFRA-604 critique 4: the pending-decision park (applied at the
    same assembly boundary as the INFRA-410 pause, right after it) must
    follow the SAME two invariants the pause does -- a running node
    carries no parked reason (``scheduler._dispatch_wait_reason`` relies
    on it), and a node's own reason is never replaced. The dispatch gate
    (``GATING_PENDING_DECISION_SQL``) already refuses both cases
    regardless of what this graph shows."""

    def test_a_pending_decision_never_masks_a_running_node(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        decision_id = _park_on_decision(database, issue_id="INFRA-1")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        running = next(
            n for n in graph.nodes if n.node_id == issue_node_id("INFRA-1")
        )
        assert running.state == "running"
        assert running.parked_reason is None
        assert running.dispatch_eligible is False
        assert decision_id  # the row exists; it just never marks this node

    def test_a_pending_decision_never_overwrites_a_node_s_own_parked_reason(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        seed_issue(database, "INFRA-2", state="queued")
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'prerequisite', ?)",
                (
                    issue_node_id("INFRA-1"),
                    issue_node_id("INFRA-2"),
                    PROJECT,
                    NOW.isoformat(),
                ),
            )
        before = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        dependent = next(
            n for n in before.nodes if n.node_id == issue_node_id("INFRA-2")
        )
        assert dependent.parked_reason == f"waiting on {issue_node_id('INFRA-1')}"

        _park_on_decision(database, issue_id="INFRA-2")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        after = next(n for n in graph.nodes if n.node_id == issue_node_id("INFRA-2"))
        # Its own prerequisite reason, unchanged -- never replaced by the
        # decision's generic "awaiting decision <id>" text.
        assert after.parked_reason == f"waiting on {issue_node_id('INFRA-1')}"
        assert after.dispatch_eligible is False

    def test_a_pending_decision_still_parks_an_otherwise_dispatchable_node(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        decision_id = _park_on_decision(database, issue_id="INFRA-1")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)

        node = next(n for n in graph.nodes if n.node_id == issue_node_id("INFRA-1"))
        assert node.parked_reason == f"awaiting decision {decision_id}"
        assert node.dispatch_eligible is False
        assert graph.eligible == ()
