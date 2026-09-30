"""Durable subagent-packet ledger tests (INFRA-186)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator import subagent_packets as subagent_packets_module
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.graph_lifecycle import (
    compute_git_worktree_identity,
    compute_worktree_identity,
)
from hermes_orchestrator.subagent_packets import (
    PacketBoundaryViolation,
    PacketRefused,
    SubagentPacket,
    SubagentPackets,
    git_changed_paths,
)
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.test_project_work_graph import text_worktree_identity

NOW = datetime(2026, 8, 30, 12, tzinfo=UTC)
SESSION_A = "11111111-2222-4333-8444-555555555555"
SESSION_B = "66666666-7777-4888-9999-aaaaaaaaaaaa"
TOOL_USE_A = "tool-use-a"
TOOL_USE_B = "tool-use-b"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def seed_active_cell(
    database: Database,
    *,
    session_id: str = SESSION_A,
    cell_id: str = "cell-demo",
    project_key: str = "demo",
) -> None:
    """INFRA-359 (correction d1dc74cc, 7.3/7.4): ``_reserve_in`` now
    refuses to create a reservation unless the packet's exact
    ``(cell_id, session_id)`` is an ACTIVE ``project_cells`` row of the
    same project -- this is the ordinary production precondition every
    real PreToolUse reservation already has (``PacketAdmission._admit``
    step 1 requires exactly this before ever reaching ``reserve``).
    ``INSERT OR IGNORE`` so a test that seeds the SAME default cell
    more than once (or relies on :func:`_default_active_cell`'s
    autouse seeding already having run) never collides on the
    ``cell_id`` primary key."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO project_cells(cell_id, project_key, "
            "state, profile_alias, session_id, created_at, updated_at) "
            "VALUES (?, ?, 'active', 'max-a', ?, ?, ?)",
            (cell_id, project_key, session_id, NOW.isoformat(), NOW.isoformat()),
        )


@pytest.fixture(autouse=True)
def _text_identity_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-371 correction 18656c91 (P0, the minted physical identity):
    every packet this module's ``create()`` helper plans names a fake
    worktree (``/work/demo`` and similar) that never exists on disk.
    Since the production write-boundary default
    (:func:`hermes_orchestrator.graph_lifecycle.compute_worktree_
    identity`) now REFUSES typed (``WorktreeIdentityUnprovable``) for a
    path that does not exist at all, those tests would now raise at
    planning time instead of getting the deterministic text-derived
    test double they assert on, so the module-level default (the store
    reads it at construction, exactly like the ``changed_paths`` seam
    the ``packets`` fixture already injects) is patched to the double
    here. The write-boundary and refusal tests below opt back into the
    real identity function explicitly."""

    monkeypatch.setattr(
        subagent_packets_module, "compute_worktree_identity", text_worktree_identity
    )


@pytest.fixture(autouse=True)
def _default_active_cell(database: Database) -> None:
    """Every packet this module's ``create()`` helper plans is bound to
    ``cell_id="cell-demo"``/``project_key="demo"``; most tests reserve
    or adopt it under the default ``session_id=SESSION_A``. Seeding
    that one ACTIVE cell for every test (INFRA-359, see
    :func:`seed_active_cell`) keeps the ~50 pre-existing reserve/adopt
    call sites in this module valid without touching each of them
    individually. A test that needs a SECOND concurrently-active cell,
    a foreign session, or an explicitly INACTIVE/absent cell seeds (or
    overrides) it directly -- ``project_cells`` allows only one active
    cell per ``project_key`` at a time (``one_active_cell_per_project``),
    so a second cell for project ``"demo"`` must never be seeded active
    at the same time as this default."""

    seed_active_cell(database)


@pytest.fixture
def packets(database: Database) -> SubagentPackets:
    # INFRA-256: settle()/accept() now independently derive the
    # worktree's changed-path set. Every fixture-created packet here
    # uses a fake, non-existent worktree ("/work/demo" and similar),
    # so the DEFAULT git-backed reader would treat it as an ordinary
    # missing directory and correctly measure no changes (see
    # `git_changed_paths`'s documented "not a directory" convention) --
    # this fixture makes that explicit and independent of cwd/git
    # availability in the test environment, matching every test in
    # this module that does not itself exercise the boundary check.
    return SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )


def create(
    packets: SubagentPackets,
    *,
    issue_id: str = "INFRA-186",
    session_id: str = SESSION_A,
    depends_on: tuple[str, ...] = (),
    allowed_files: tuple[str, ...] = ("src/hermes_orchestrator/foo.py",),
    model_tier: str = "sonnet",
    worktree: str = "/work/demo",
) -> SubagentPacket:
    return packets.create(
        issue_id=issue_id,
        project_key="demo",
        cell_id="cell-demo",
        session_id=session_id,
        generation=1,
        model_tier=model_tier,
        effort="medium",
        allowed_files=allowed_files,
        worktree=worktree,
        depends_on=depends_on,
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )


def events_of(database: Database, event_type: str) -> list[str]:
    rows = database.execute(
        "SELECT aggregate_id FROM events WHERE event_type = ?",
        (event_type,),
    ).fetchall()
    return [str(row["aggregate_id"]) for row in rows]


def event_payloads(database: Database, event_type: str) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "ORDER BY sequence ASC",
        (event_type,),
    ).fetchall()
    return [dict(json.loads(str(row["payload_json"]))) for row in rows]


def boundary_violation_events(
    database: Database, packet_id: str
) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'subagent_packet.boundary_violation' AND aggregate_id = ? "
        "ORDER BY sequence ASC",
        (packet_id,),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


def test_create_returns_a_planned_packet_and_journals_it(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets)

    assert packet.state == "planned"
    assert packet.issue_id == "INFRA-186"
    assert packet.model_tier == "sonnet"
    assert packet.allowed_files == ("src/hermes_orchestrator/foo.py",)
    assert packet.depends_on == ()
    assert packet.evidence is None
    assert packets.get(packet.packet_id) == packet
    assert events_of(database, "subagent_packet.planned") == [packet.packet_id]


def test_create_refuses_unknown_model_tier(packets: SubagentPackets) -> None:
    with pytest.raises(PacketRefused):
        create(packets, model_tier="gpt-5.6-sol")


def test_create_accepts_every_configured_tier(packets: SubagentPackets) -> None:
    """INFRA-476: ``plan`` validates ``model_tier`` against
    ``PACKET_MODEL_TIERS``, so a tier absent from it cannot be launched
    as a child at all -- ``opus`` joins the three original tiers now
    that the Builder lead itself runs on Opus and delegates bounded
    implementation slices at the same tier."""

    from hermes_orchestrator.model_tiers import KNOWN_TIER_NAMES
    from hermes_orchestrator.subagent_packets import PACKET_MODEL_TIERS

    assert set(PACKET_MODEL_TIERS) == set(KNOWN_TIER_NAMES)
    for tier in PACKET_MODEL_TIERS:
        packet = create(packets, model_tier=tier)
        assert packet.model_tier == tier


def test_create_refuses_empty_allowed_files(packets: SubagentPackets) -> None:
    with pytest.raises(PacketRefused):
        create(packets, allowed_files=())


def test_create_refuses_missing_dependency(packets: SubagentPackets) -> None:
    with pytest.raises(PacketRefused):
        create(packets, depends_on=("does-not-exist",))


def test_create_writes_dependency_edges_in_the_same_transaction(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-280: a packet's dependencies are durable ``work_edges`` rows
    (kind='prerequisite', from_node/to_node='packet:<id>'),
    written on the same connection/transaction as the packet insert
    itself -- not the legacy ``depends_on_json`` column, which a NEW
    packet always leaves as the neutral ``'[]'`` (kept only for
    historical readability; see migration 0108)."""

    dependency_a = create(packets, allowed_files=("src/hermes_orchestrator/a.py",))
    dependency_b = create(packets, allowed_files=("src/hermes_orchestrator/b.py",))
    dependent = create(
        packets,
        allowed_files=("src/hermes_orchestrator/c.py",),
        depends_on=(dependency_a.packet_id, dependency_b.packet_id),
    )

    assert set(dependent.depends_on) == {
        dependency_a.packet_id,
        dependency_b.packet_id,
    }
    raw_depends_on_json = database.execute(
        "SELECT depends_on_json FROM subagent_packets WHERE packet_id = ?",
        (dependent.packet_id,),
    ).fetchone()["depends_on_json"]
    assert json.loads(str(raw_depends_on_json)) == []

    edges = {
        (
            str(row["from_node"]),
            str(row["to_node"]),
            str(row["project_key"]),
            str(row["kind"]),
        )
        for row in database.execute(
            "SELECT from_node, to_node, project_key, kind FROM work_edges "
            "WHERE to_node = ?",
            (f"packet:{dependent.packet_id}",),
        ).fetchall()
    }
    assert edges == {
        (
            f"packet:{dependency_a.packet_id}",
            f"packet:{dependent.packet_id}",
            "demo",
            "prerequisite",
        ),
        (
            f"packet:{dependency_b.packet_id}",
            f"packet:{dependent.packet_id}",
            "demo",
            "prerequisite",
        ),
    }


def test_upsert_edge_in_same_endpoints_never_diverges_from_packet_readers(
    packets: SubagentPackets, database: Database
) -> None:
    """Sol correction 3039b114 (INFRA-280 packet 3 rework), acceptance
    criterion: a packet dependency edge and the already-supported
    ``WorkGraphStore.upsert_edge_in``, called with its own normal
    default for the SAME endpoint pair, use the SAME
    ``kind='prerequisite'`` meaning -- so a same-endpoint graph upsert
    (e.g. an ordinary work-graph caller re-deriving structure) is a
    genuine no-op, never a silent kind rewrite that would make
    ``SubagentPackets.reserve`` disagree with ``build_graph``."""

    from hermes_orchestrator.events import EventStore as _EventStore
    from hermes_orchestrator.project_work_graph import (
        WorkGraphStore,
        build_graph,
        packet_node_id,
    )
    from hermes_orchestrator.work_context import _packet_dependency_ids

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state) VALUES ('INFRA-186', 'demo', 1, 'in_development')"
        )

    dependency = create(packets, allowed_files=("src/hermes_orchestrator/a.py",))
    dependent = create(
        packets,
        allowed_files=("src/hermes_orchestrator/b.py",),
        depends_on=(dependency.packet_id,),
    )

    store = WorkGraphStore(database, events=_EventStore(database), now=lambda: NOW)
    store.upsert_edge(
        from_node=packet_node_id(dependency.packet_id),
        to_node=packet_node_id(dependent.packet_id),
        project_key="demo",
    )

    edge_rows = database.execute(
        "SELECT kind FROM work_edges WHERE from_node = ? AND to_node = ?",
        (
            packet_node_id(dependency.packet_id),
            packet_node_id(dependent.packet_id),
        ),
    ).fetchall()
    assert len(edge_rows) == 1
    assert str(edge_rows[0]["kind"]) == "prerequisite"

    dependent_node_id = packet_node_id(dependent.packet_id)

    # Reader 1: build_graph.
    graph = build_graph(database, "demo", now=NOW, slot_limit=6)
    node = next(n for n in graph.nodes if n.node_id == dependent_node_id)
    assert node.dependency_ready is False
    assert node.parked_reason == f"waiting on {packet_node_id(dependency.packet_id)}"

    # Reader 2: work_context.
    assert _packet_dependency_ids(
        database, dependent.packet_id, "demo"
    ) == [dependency.packet_id]

    # Reader 3: SubagentPackets.reserve -- refused while the dependency
    # is not yet accepted...
    with pytest.raises(PacketRefused, match=dependency.packet_id):
        packets.reserve(
            dependent.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
        )

    # ...and, once accepted, every reader converges on "ready" together.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE subagent_packets SET state = 'accepted' WHERE packet_id = ?",
            (dependency.packet_id,),
        )

    graph_after = build_graph(database, "demo", now=NOW, slot_limit=6)
    node_after = next(
        n for n in graph_after.nodes if n.node_id == dependent_node_id
    )
    assert node_after.dependency_ready is True
    assert node_after.parked_reason is None

    reserved = packets.reserve(
        dependent.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    assert reserved.state == "reserved"


class _ExplodingEvents:
    """Wraps a real :class:`EventStore`, raising once on the packet's own
    ``subagent_packet.planned`` append -- everything ``create`` wrote
    before that append (the packet row AND its ``work_edges`` rows) is
    still inside the one open transaction at that point, so this proves
    the whole write rolls back together, not just part of it."""

    def __init__(self, real: EventStore) -> None:
        self._real = real

    def append(self, connection, event):
        if event.event_type == "subagent_packet.planned":
            raise RuntimeError("simulated failure after packet+edge writes")
        return self._real.append(connection, event)


def test_create_rolls_back_packet_and_edges_together_then_replays_identically(
    database: Database,
) -> None:
    """INFRA-280: a failure injected after the packet insert (and its
    dependency edges, both already written on the same connection) rolls
    EVERYTHING back -- no orphaned packet row, no orphaned edge. A
    subsequent, ordinary retry of the identical creation then succeeds
    and produces the exact same edge shape a first, clean attempt would
    have -- the earlier failed attempt left nothing durable to diverge
    from."""

    real_events = EventStore(database)
    dependency_packets = SubagentPackets(
        database,
        events=real_events,
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    dependency = create(dependency_packets, issue_id="INFRA-186-dep")

    failing_packets = SubagentPackets(
        database,
        events=_ExplodingEvents(real_events),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    with pytest.raises(RuntimeError):
        create(failing_packets, depends_on=(dependency.packet_id,))

    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM subagent_packets WHERE issue_id = ?",
            ("INFRA-186",),
        ).fetchone()["n"]
        == 0
    )
    # INFRA-349 (vertical A): restricted to ``kind = 'prerequisite'`` --
    # ``dependency`` legitimately has its OWN ``kind='parent'`` edge
    # (``packet:<dependency> -> issue:INFRA-186-dep``, written by its
    # own successful ``create`` above, untouched by the failed one
    # below), which also has ``from_node = packet:<dependency>`` and
    # would otherwise be miscounted as an orphaned prerequisite here.
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM work_edges "
            "WHERE from_node = ? AND kind = 'prerequisite'",
            (f"packet:{dependency.packet_id}",),
        ).fetchone()["n"]
        == 0
    )

    replay_packets = SubagentPackets(
        database,
        events=real_events,
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    replayed = create(replay_packets, depends_on=(dependency.packet_id,))

    assert replayed.depends_on == (dependency.packet_id,)
    edge = database.execute(
        "SELECT from_node, to_node, project_key, kind FROM work_edges "
        "WHERE to_node = ?",
        (f"packet:{replayed.packet_id}",),
    ).fetchone()
    assert (
        str(edge["from_node"]),
        str(edge["to_node"]),
        str(edge["project_key"]),
        str(edge["kind"]),
    ) == (
        f"packet:{dependency.packet_id}",
        f"packet:{replayed.packet_id}",
        "demo",
        "prerequisite",
    )


def test_create_rolls_back_the_parent_edge_with_the_packet_then_replays_identically(
    database: Database,
) -> None:
    """INFRA-349 (vertical A): the same rollback/replay discipline
    ``test_create_rolls_back_packet_and_edges_together_then_replays_
    identically`` proves for prerequisite edges applies verbatim to the
    new ``kind='parent'`` edge -- it is written on the SAME connection
    ahead of the ``subagent_packet.planned`` event append
    ``_ExplodingEvents`` interrupts, so a failure there rolls the
    parent edge back with the packet row, and an ordinary retry then
    produces the identical parent edge a first, clean attempt would
    have."""

    real_events = EventStore(database)
    failing_packets = SubagentPackets(
        database,
        events=_ExplodingEvents(real_events),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    with pytest.raises(RuntimeError):
        create(failing_packets)

    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM subagent_packets WHERE issue_id = ?",
            ("INFRA-186",),
        ).fetchone()["n"]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM work_edges WHERE to_node = 'issue:INFRA-186' "
            "AND kind = 'parent'",
        ).fetchone()["n"]
        == 0
    )

    replay_packets = SubagentPackets(
        database,
        events=real_events,
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    replayed = create(replay_packets)

    edge = database.execute(
        "SELECT from_node, to_node, project_key, kind FROM work_edges "
        "WHERE from_node = ? AND kind = 'parent'",
        (f"packet:{replayed.packet_id}",),
    ).fetchone()
    assert (
        str(edge["from_node"]),
        str(edge["to_node"]),
        str(edge["project_key"]),
        str(edge["kind"]),
    ) == (
        f"packet:{replayed.packet_id}",
        "issue:INFRA-186",
        "demo",
        "parent",
    )


def test_create_writes_exactly_one_parent_edge_never_confused_with_prerequisites(
    packets: SubagentPackets, database: Database
) -> None:
    dependency = create(packets, issue_id="INFRA-186-dep")
    packet = create(packets, depends_on=(dependency.packet_id,))

    parent_rows = database.execute(
        "SELECT from_node, to_node FROM work_edges "
        "WHERE from_node = ? AND kind = 'parent'",
        (f"packet:{packet.packet_id}",),
    ).fetchall()
    assert [
        (str(row["from_node"]), str(row["to_node"])) for row in parent_rows
    ] == [(f"packet:{packet.packet_id}", "issue:INFRA-186")]

    prerequisite_rows = database.execute(
        "SELECT from_node, to_node FROM work_edges "
        "WHERE to_node = ? AND kind = 'prerequisite'",
        (f"packet:{packet.packet_id}",),
    ).fetchall()
    assert [
        (str(row["from_node"]), str(row["to_node"])) for row in prerequisite_rows
    ] == [(f"packet:{dependency.packet_id}", f"packet:{packet.packet_id}")]


def test_create_refuses_a_foreign_owned_parent_endpoint_pair_atomically(
    database: Database,
) -> None:
    """Sol correction 518079a3 (INFRA-349 packet 2 rework), required
    test (1): a different project already owning the EXACT
    ``packet:<id> -> issue:<id>`` endpoint pair -- under ANY kind -- is
    the same cross-project ownership proof
    ``WorkGraphStore.upsert_edge_in`` already applies
    (``assert_edge_pair_owner_in``). ``create`` must call it BEFORE
    inserting its own ``kind='parent'`` row so a foreign sibling rolls
    back the whole transaction: the packet row, its prerequisite edges,
    AND the parent edge -- zero writes, not a partially-created
    packet."""

    from hermes_orchestrator.project_work_graph import WorkEdgeForeignOwner

    real_events = EventStore(database)
    packets = SubagentPackets(
        database,
        events=real_events,
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
        ids=lambda: "foreign-target",
    )

    # A sibling fact for the EXACT endpoint pair this create() call is
    # about to write its parent edge for -- ``packet:foreign-target ->
    # issue:INFRA-186`` -- durably owned by a different project, under
    # a DIFFERENT kind (proving the check is not merely a same-kind
    # collision guard).
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_edges "
            "(from_node, to_node, project_key, kind, created_at) "
            "VALUES ('packet:foreign-target', 'issue:INFRA-186', "
            "'other-project', 'prerequisite', ?)",
            (NOW.isoformat(),),
        )
    before = database.execute(
        "SELECT from_node, to_node, project_key, kind, created_at "
        "FROM work_edges WHERE from_node = 'packet:foreign-target'"
    ).fetchall()
    before_dump = [tuple(row) for row in before]

    with pytest.raises(WorkEdgeForeignOwner, match="other-project"):
        create(packets)

    # Zero writes: no packet row, no dependency edges, no parent edge.
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM subagent_packets "
            "WHERE packet_id = 'foreign-target'"
        ).fetchone()["n"]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM work_edges "
            "WHERE from_node = 'packet:foreign-target' AND kind = 'parent'"
        ).fetchone()["n"]
        == 0
    )
    # The foreign sibling row is byte-for-byte unchanged.
    after = database.execute(
        "SELECT from_node, to_node, project_key, kind, created_at "
        "FROM work_edges WHERE from_node = 'packet:foreign-target'"
    ).fetchall()
    after_dump = [tuple(row) for row in after]
    assert after_dump == before_dump


def test_create_refuses_a_same_project_wrong_parent_without_reporting_success(
    database: Database,
) -> None:
    """Sol correction 69e54e2a (INFRA-349 packet 2, Important), required
    test (1) and Sol's exact reproduction: an orphan ``kind='parent'``
    row already durably points ``packet:packet-1`` at
    ``issue:WRONG`` -- under the SAME project -- before ``create`` is
    ever called for that deterministic packet id. ``assert_edge_pair_
    owner_in`` alone cannot catch this (the pair it checks,
    ``packet:packet-1 -> issue:INFRA-1``, has no existing row at all),
    so ``INSERT OR IGNORE`` used to be silently dropped by
    ``work_edges_single_parent_idx`` while ``create`` still returned a
    successfully created packet. It must now raise
    ``PacketParentConflict``, write nothing (no packet row, no parent
    edge for the correct pair), and leave the orphan edge untouched."""

    from hermes_orchestrator.project_work_graph import PacketParentConflict

    real_events = EventStore(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_edges "
            "(from_node, to_node, project_key, kind, created_at) "
            "VALUES ('packet:packet-1', 'issue:WRONG', 'demo', 'parent', ?)",
            (NOW.isoformat(),),
        )
    before = database.execute(
        "SELECT from_node, to_node, project_key, kind, created_at "
        "FROM work_edges WHERE from_node = 'packet:packet-1'"
    ).fetchall()
    before_dump = [tuple(row) for row in before]

    packets = SubagentPackets(
        database,
        events=real_events,
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
        ids=lambda: "packet-1",
    )

    with pytest.raises(PacketParentConflict, match="issue:WRONG"):
        create(packets, issue_id="INFRA-1")

    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM subagent_packets "
            "WHERE packet_id = 'packet-1'"
        ).fetchone()["n"]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM work_edges "
            "WHERE from_node = 'packet:packet-1' AND to_node = 'issue:INFRA-1'"
        ).fetchone()["n"]
        == 0
    )
    after = database.execute(
        "SELECT from_node, to_node, project_key, kind, created_at "
        "FROM work_edges WHERE from_node = 'packet:packet-1'"
    ).fetchall()
    after_dump = [tuple(row) for row in after]
    assert after_dump == before_dump


def test_create_is_idempotent_when_replayed_against_its_own_exact_parent(
    database: Database,
) -> None:
    """Sol correction 69e54e2a (packet 2, Important), required test (3):
    an exact-parent replay -- the packet doesn't exist yet, but its
    own future ``kind='parent'`` row already durably exists (a prior
    attempt that wrote the edge and crashed before the packet row
    itself, or an out-of-band repair) -- must be idempotent: ``create``
    writes the packet row without re-inserting the parent edge, and
    reports the packet successfully, not a conflict."""

    real_events = EventStore(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_edges "
            "(from_node, to_node, project_key, kind, created_at) "
            "VALUES ('packet:packet-2', 'issue:INFRA-1', 'demo', 'parent', ?)",
            (NOW.isoformat(),),
        )

    packets = SubagentPackets(
        database,
        events=real_events,
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
        ids=lambda: "packet-2",
    )

    created = create(packets, issue_id="INFRA-1")
    assert created.packet_id == "packet-2"

    rows = database.execute(
        "SELECT to_node, project_key, created_at FROM work_edges "
        "WHERE from_node = 'packet:packet-2' AND kind = 'parent'"
    ).fetchall()
    assert len(rows) == 1
    assert str(rows[0]["to_node"]) == "issue:INFRA-1"
    # The pre-existing edge's own created_at was never touched by a
    # (no-op) re-insert.
    assert str(rows[0]["created_at"]) == NOW.isoformat()


class TestBackfillParentEdges:
    """INFRA-349 (vertical A): ``SubagentPackets.backfill_parent_edges``
    is the migration-free repair for a packet row that predates
    :meth:`SubagentPackets.create` writing its own parent edge."""

    def _seed_bare_packet(
        self, database: Database, packet_id: str, *, issue_id: str
    ) -> None:
        """A packet row written the way a pre-vertical-A ``create``
        would have -- no ``kind='parent'`` edge at all."""

        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO subagent_packets("
                "packet_id, issue_id, project_key, cell_id, session_id, "
                "generation, model_tier, effort, allowed_files_json, "
                "worktree, depends_on_json, red_test, verification_json, "
                "invariants, resource_note, state, created_at, updated_at) "
                "VALUES (?, ?, 'demo', 'cell-demo', ?, 1, 'sonnet', "
                "'medium', '[\"src/a.py\"]', '/work/demo', '[]', "
                "'tests/test_x.py::test_red', '[]', 'inv', 'note', "
                "'planned', ?, ?)",
                (
                    packet_id,
                    issue_id,
                    SESSION_A,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )

    def test_backfill_inserts_the_missing_parent_edge_for_a_bare_packet(
        self, packets: SubagentPackets, database: Database
    ) -> None:
        self._seed_bare_packet(database, "bare-packet", issue_id="INFRA-186")

        assert (
            database.execute(
                "SELECT COUNT(*) AS n FROM work_edges WHERE kind = 'parent'"
            ).fetchone()["n"]
            == 0
        )

        inserted = packets.backfill_parent_edges("demo")

        assert inserted == 1
        edge = database.execute(
            "SELECT from_node, to_node, project_key, kind FROM work_edges "
            "WHERE kind = 'parent'"
        ).fetchone()
        assert (
            str(edge["from_node"]),
            str(edge["to_node"]),
            str(edge["project_key"]),
            str(edge["kind"]),
        ) == ("packet:bare-packet", "issue:INFRA-186", "demo", "parent")

    def test_backfill_is_idempotent_across_repeated_and_interleaved_calls(
        self, packets: SubagentPackets, database: Database
    ) -> None:
        self._seed_bare_packet(database, "bare-1", issue_id="INFRA-186")
        self._seed_bare_packet(database, "bare-2", issue_id="INFRA-186-dep")
        # A packet ``create`` already gave its own parent edge to --
        # backfill must never duplicate or disturb it.
        created = create(packets, issue_id="INFRA-777")

        first = packets.backfill_parent_edges("demo")
        assert first == 2  # bare-1, bare-2 -- created's edge already exists

        second = packets.backfill_parent_edges("demo")
        assert second == 0

        rows = database.execute(
            "SELECT from_node, to_node FROM work_edges WHERE kind = 'parent' "
            "ORDER BY from_node"
        ).fetchall()
        assert sorted(
            (str(r["from_node"]), str(r["to_node"])) for r in rows
        ) == sorted(
            [
                ("packet:bare-1", "issue:INFRA-186"),
                ("packet:bare-2", "issue:INFRA-186-dep"),
                (f"packet:{created.packet_id}", "issue:INFRA-777"),
            ]
        )

    def test_backfill_inserts_parent_even_when_endpoint_already_exists_as_prerequisite(
        self, packets: SubagentPackets, database: Database
    ) -> None:
        """INFRA-349 (Sol correction 518079a3, packet 2), required test
        (2): a pre-existing ``kind='prerequisite'`` row for the EXACT
        endpoint pair the parent backfill is about to write
        (``packet:bare-x -> issue:INFRA-500``) must never suppress the
        parent fact -- under the pre-0110 ``(from_node, to_node)`` key,
        ``INSERT OR IGNORE`` would have treated that key as
        already-handled and silently skipped the parent row forever.
        With migration 0110's ``(from_node, to_node, kind)`` key, both
        rows coexist and the prerequisite row's own readiness meaning
        is completely unchanged by the parent backfill running."""

        self._seed_bare_packet(database, "bare-x", issue_id="INFRA-500")
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, 'demo', 'prerequisite', ?)",
                ("packet:bare-x", "issue:INFRA-500", NOW.isoformat()),
            )

        inserted = packets.backfill_parent_edges("demo")

        assert inserted == 1
        rows = database.execute(
            "SELECT kind, project_key, created_at FROM work_edges "
            "WHERE from_node = 'packet:bare-x' AND to_node = 'issue:INFRA-500' "
            "ORDER BY kind"
        ).fetchall()
        kinds = [str(row["kind"]) for row in rows]
        assert kinds == ["parent", "prerequisite"]
        # The pre-existing prerequisite row is byte-for-byte untouched --
        # same project_key and created_at it was seeded with.
        prerequisite_row = next(r for r in rows if str(r["kind"]) == "prerequisite")
        assert str(prerequisite_row["project_key"]) == "demo"
        assert str(prerequisite_row["created_at"]) == NOW.isoformat()

        # A second call is a no-op: both rows already exist.
        assert packets.backfill_parent_edges("demo") == 0

    def test_backfill_only_touches_its_own_project(
        self, packets: SubagentPackets, database: Database
    ) -> None:
        self._seed_bare_packet(database, "other-bare", issue_id="OTHER-1")
        with database.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET project_key = 'other-project' "
                "WHERE packet_id = 'other-bare'"
            )

        inserted = packets.backfill_parent_edges("demo")

        assert inserted == 0
        assert (
            database.execute(
                "SELECT COUNT(*) AS n FROM work_edges WHERE kind = 'parent'"
            ).fetchone()["n"]
            == 0
        )

    def test_backfill_refuses_atomically_when_any_pair_is_foreign_owned(
        self, packets: SubagentPackets, database: Database
    ) -> None:
        """Sol correction 518079a3 (INFRA-349 packet 2 rework), required
        test (2): the per-project backfill must preflight the WHOLE
        affected set -- every packet still missing its parent edge --
        with the SAME shared ownership proof ``upsert_edge_in`` and
        ``create`` use, and refuse the ENTIRE call with zero insertions
        when even one candidate pair is foreign-owned. ``bare-good``'s
        pair is perfectly fine on its own; it must NOT be inserted just
        because ``bare-bad`` (checked in the same call) is foreign-owned
        -- this is a preflight over the whole set, never a partial,
        best-effort backfill."""

        from hermes_orchestrator.project_work_graph import WorkEdgeForeignOwner

        self._seed_bare_packet(database, "bare-good", issue_id="INFRA-501")
        self._seed_bare_packet(database, "bare-bad", issue_id="INFRA-502")
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES ('packet:bare-bad', 'issue:INFRA-502', "
                "'other-project', 'prerequisite', ?)",
                (NOW.isoformat(),),
            )
        before = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:bare-bad'"
        ).fetchall()
        before_dump = [tuple(row) for row in before]

        with pytest.raises(WorkEdgeForeignOwner, match="other-project"):
            packets.backfill_parent_edges("demo")

        # Zero insertions -- including for the perfectly fine sibling
        # candidate checked in the same call.
        assert (
            database.execute(
                "SELECT COUNT(*) AS n FROM work_edges WHERE kind = 'parent'"
            ).fetchone()["n"]
            == 0
        )
        # The foreign row is byte-for-byte unchanged.
        after = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:bare-bad'"
        ).fetchall()
        after_dump = [tuple(row) for row in after]
        assert after_dump == before_dump

    def test_backfill_refuses_atomically_for_a_same_project_wrong_parent(
        self, packets: SubagentPackets, database: Database
    ) -> None:
        """Sol correction 69e54e2a (packet 2, Important), required test
        (1): a SAME-project row already durably points
        ``packet:bare-wrong`` at the wrong issue -- the shape
        ``assert_edge_pair_owner_in`` alone never catches, because the
        EXPECTED pair (``packet:bare-wrong -> issue:INFRA-503``) has no
        existing row at all. The whole call must refuse atomically
        (``PacketParentConflict``, zero insertions) rather than
        reporting ``bare-wrong`` as successfully backfilled while its
        durable parent stays wrong -- and must not insert for
        ``bare-good``, checked in the same preflight sweep, either."""

        from hermes_orchestrator.project_work_graph import PacketParentConflict

        self._seed_bare_packet(database, "bare-good", issue_id="INFRA-504")
        self._seed_bare_packet(database, "bare-wrong", issue_id="INFRA-503")
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES ('packet:bare-wrong', 'issue:WRONG-PARENT', "
                "'demo', 'parent', ?)",
                (NOW.isoformat(),),
            )
        before = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:bare-wrong'"
        ).fetchall()
        before_dump = [tuple(row) for row in before]

        with pytest.raises(PacketParentConflict, match="issue:WRONG-PARENT"):
            packets.backfill_parent_edges("demo")

        # Zero insertions -- including for the perfectly fine sibling.
        # The ONLY ``kind='parent'`` row anywhere is the pre-existing
        # wrong one seeded above; ``bare-good`` never got its edge.
        assert (
            database.execute(
                "SELECT COUNT(*) AS n FROM work_edges WHERE kind = 'parent'"
            ).fetchone()["n"]
            == 1
        )
        assert (
            database.execute(
                "SELECT COUNT(*) AS n FROM work_edges "
                "WHERE from_node = 'packet:bare-good' AND kind = 'parent'"
            ).fetchone()["n"]
            == 0
        )
        after = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:bare-wrong'"
        ).fetchall()
        after_dump = [tuple(row) for row in after]
        assert after_dump == before_dump

    def test_backfill_returns_the_actual_inserted_count_on_a_clean_replay(
        self, packets: SubagentPackets, database: Database
    ) -> None:
        """Sol correction 69e54e2a (packet 2, Important), required test
        (3): the exact-parent replay -- calling ``backfill_parent_edges``
        again after it already inserted every missing edge -- must
        report the ACTUAL number of rows inserted (0, everything
        already exact), never a stale count of "candidates handled"."""

        self._seed_bare_packet(database, "bare-1", issue_id="INFRA-186")
        self._seed_bare_packet(database, "bare-2", issue_id="INFRA-186-dep")

        first = packets.backfill_parent_edges("demo")
        assert first == 2

        second = packets.backfill_parent_edges("demo")
        assert second == 0

        rows = database.execute(
            "SELECT from_node, to_node FROM work_edges WHERE kind = 'parent'"
        ).fetchall()
        assert len(rows) == 2

    def test_backfill_refuses_atomically_for_a_foreign_owned_exact_parent_row(
        self, packets: SubagentPackets, database: Database
    ) -> None:
        """Sol correction 819f87ec (packet 1, Important), required test
        (2): the affected-set query's ``NOT EXISTS`` previously matched
        an EXACT ``(from_node, to_node, kind='parent')`` row regardless
        of its ``project_key`` -- so a packet whose exact parent
        endpoint is durably owned by ANOTHER project was excluded from
        the candidate set entirely and this method reported 0 (nothing
        to do) while the packet stayed permanently parentless in its
        OWN project's graph. It must now surface as a
        ``PacketParentConflict`` refusal instead, leave the foreign row
        byte-for-byte unchanged, and never expose the packet as
        correctly parented in ``build_graph('demo')``."""

        from hermes_orchestrator.project_work_graph import (
            PacketParentConflict,
            build_graph,
        )

        self._seed_bare_packet(database, "bare-foreign", issue_id="INFRA-600")
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES ('packet:bare-foreign', 'issue:INFRA-600', "
                "'other-project', 'parent', ?)",
                (NOW.isoformat(),),
            )
        before = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:bare-foreign'"
        ).fetchall()
        before_dump = [tuple(row) for row in before]

        with pytest.raises(PacketParentConflict, match="other-project"):
            packets.backfill_parent_edges("demo")

        # Zero insertions -- the packet stayed OUT of the returned
        # count entirely before this fix; now it refuses instead.
        assert (
            database.execute(
                "SELECT COUNT(*) AS n FROM work_edges "
                "WHERE kind = 'parent' AND project_key = 'demo'"
            ).fetchone()["n"]
            == 0
        )
        after = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:bare-foreign'"
        ).fetchall()
        after_dump = [tuple(row) for row in after]
        assert after_dump == before_dump

        # Never silently exposed as correctly parented in its OWN
        # project's graph.
        graph = build_graph(database, "demo", now=NOW, slot_limit=6)
        node = next(
            n for n in graph.nodes if n.node_id == "packet:bare-foreign"
        )
        assert node.parent_node_id is None


def _seed_team(database: Database, project_key: str, *, state: str) -> None:
    """A minimal ``project_teams`` row (INFRA-331): only the columns
    ``project_is_decommissioned`` and its live/retired predicates read."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES (?, 1, ?, '/repo', 'main', ?, ?)",
            (project_key, state, NOW.isoformat(), NOW.isoformat()),
        )


def test_create_refuses_for_a_decommissioned_project(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-331: a project whose only ``project_teams`` row is retired
    (no live team) refuses a fresh packet before any write."""

    _seed_team(database, "gone", state="retired")

    with pytest.raises(PacketRefused, match="decommissioned"):
        packets.create(
            issue_id="INFRA-186",
            project_key="gone",
            cell_id="cell-gone",
            session_id=SESSION_A,
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=("src/hermes_orchestrator/foo.py",),
            worktree="/work/gone",
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )

    assert (
        database.scalar(
            "SELECT COUNT(*) FROM subagent_packets WHERE project_key = 'gone'"
        )
        == 0
    )


def test_create_proceeds_with_a_live_team(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-331: a live (non-retired) team row is not a decommission;
    the packet plans exactly as before the guard existed."""

    _seed_team(database, "live-proj", state="ready")

    packet = packets.create(
        issue_id="INFRA-186",
        project_key="live-proj",
        cell_id="cell-live",
        session_id=SESSION_A,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree="/work/live-proj",
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )

    assert packet.state == "planned"


def test_get_refuses_unknown_packet(packets: SubagentPackets) -> None:
    with pytest.raises(KeyError):
        packets.get("does-not-exist")


def test_reserve_refuses_unknown_packet(packets: SubagentPackets) -> None:
    with pytest.raises(PacketRefused):
        packets.reserve(
            "does-not-exist", session_id=SESSION_A, tool_use_id=TOOL_USE_A
        )


def test_reserve_refuses_a_foreign_session(packets: SubagentPackets) -> None:
    packet = create(packets, session_id=SESSION_A)

    with pytest.raises(PacketRefused):
        packets.reserve(
            packet.packet_id, session_id=SESSION_B, tool_use_id=TOOL_USE_A
        )


def test_reserve_refuses_when_the_packets_cell_has_no_active_row(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-359 (correction d1dc74cc, P1): ``_reserve_in`` proves the
    packet's exact ``(cell_id, session_id)`` is an ACTIVE
    ``project_cells`` row of the same project BEFORE creating a
    reservation -- otherwise the reservation would be durable but
    invisible to ``active_workers`` (which only iterates active
    cells), letting it bypass the cap entirely. A packet bound to a
    session with NO active cell at all (never seeded) refuses with
    zero writes."""

    packet = create(packets, session_id=SESSION_B, issue_id="INFRA-no-cell")
    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="cell is not active"):
        packets.reserve(
            packet.packet_id, session_id=SESSION_B, tool_use_id=TOOL_USE_A
        )

    assert row_snapshot(database, packet.packet_id) == before_row
    assert all_event_rows(database) == before_events
    assert packets.get(packet.packet_id).state == "planned"


def test_reserve_refuses_when_the_cell_is_deactivated_before_the_cas(
    packets: SubagentPackets, database: Database
) -> None:
    """Competing mutation: the packet's cell was ACTIVE at the moment
    the packet was planned (and at any earlier precheck a caller might
    have run), but a second writer deactivates it before this
    reservation's own CAS -- ``_reserve_in`` re-proves the cell's
    identity fresh, inside its own transaction, so the stale state a
    precheck saw can never be trusted; the reservation refuses with
    zero writes rather than reading through a snapshot that is no
    longer true."""

    packet = create(packets, session_id=SESSION_A, issue_id="INFRA-cell-deactivated")

    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'failed' WHERE cell_id = ?",
            ("cell-demo",),
        )

    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="cell is not active"):
        packets.reserve(
            packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
        )

    assert row_snapshot(database, packet.packet_id) == before_row
    assert all_event_rows(database) == before_events
    assert packets.get(packet.packet_id).state == "planned"


def test_reserve_is_exactly_once(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets)

    reserved = packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    assert reserved.state == "reserved"

    with pytest.raises(PacketRefused):
        packets.reserve(
            packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_B
        )

    assert events_of(database, "subagent_packet.reserved") == [packet.packet_id]


def test_two_concurrent_reserves_for_the_last_slot_exactly_one_wins(
    packets: SubagentPackets, database: Database, tmp_path: Path
) -> None:
    """INFRA-359 competing mutation: two DIFFERENT connections racing to
    reserve the project's LAST active-worker slot must have exactly one
    winner. The gate now counts through ``execution_occupancy.
    active_workers`` (project-wide, live executions plus unpaired
    reservations) instead of a per-cell reserved-row count, but the
    race-safety mechanism is unchanged -- the count and the CAS run
    inside the same ``BEGIN IMMEDIATE`` transaction, so sqlite's own
    writer-serialization is what makes this safe, exactly as before."""

    # The default active cell (cell-demo/demo/SESSION_A) is already
    # seeded by the module's autouse ``_default_active_cell`` fixture.
    with database.transaction() as connection:
        # Five of the six contract slots are already live, BOUND
        # executions for this same session -- exactly one slot remains
        # project-wide. Bound (not NULL) ``tool_use_id`` values matter:
        # exact-identity pairing (section 7.3) never merges two
        # UNRELATED unbound facts into one worker by count alone, which
        # would blur this fixture's exact boundary.
        for index in range(5):
            connection.execute(
                "INSERT INTO lead_children(session_id, child_id, "
                "execution, state, started_at, completed_at, "
                "tool_use_id) VALUES (?, ?, 1, 'started', ?, NULL, ?)",
                (SESSION_A, f"occ-{index}", NOW.isoformat(), f"occ-tool-{index}"),
            )

    first = create(packets, issue_id="INFRA-race", allowed_files=("src/a.py",))
    second = create(packets, issue_id="INFRA-race", allowed_files=("src/b.py",))

    db_path = tmp_path / "state.db"
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def _race(name: str, packet_id: str, tool_use_id: str) -> None:
        # Each thread owns its OWN connection -- sqlite3 connections
        # are not cross-thread safe, and this is also the honest shape
        # of two real, independent PreToolUse gate invocations.
        thread_database = Database.open(db_path)
        try:
            client = SubagentPackets(
                thread_database,
                events=EventStore(thread_database),
                now=lambda: NOW,
                changed_paths=lambda worktree: frozenset(),
            )
            barrier.wait(timeout=5)
            try:
                client.reserve(
                    packet_id, session_id=SESSION_A, tool_use_id=tool_use_id
                )
                outcomes[name] = "reserved"
            except PacketRefused as error:
                outcomes[name] = str(error)
        finally:
            thread_database.close()

    thread_a = threading.Thread(target=_race, args=("a", first.packet_id, "race-a"))
    thread_b = threading.Thread(target=_race, args=("b", second.packet_id, "race-b"))
    thread_a.start()
    thread_b.start()
    thread_a.join(timeout=10)
    thread_b.join(timeout=10)

    assert set(outcomes) == {"a", "b"}
    winners = [name for name, outcome in outcomes.items() if outcome == "reserved"]
    losers = [name for name, outcome in outcomes.items() if outcome != "reserved"]
    assert len(winners) == 1
    assert len(losers) == 1
    assert "active child limit reached (6)" in str(outcomes[losers[0]])

    # Exactly-once, durably: the winner is reserved, the loser is still
    # planned, and the project holds exactly six active workers, never
    # seven.
    reserved_count = int(
        database.scalar(
            "SELECT count(*) FROM subagent_packets WHERE state = 'reserved' "
            "AND issue_id = 'INFRA-race'"
        )
    )
    assert reserved_count == 1
    planned_count = int(
        database.scalar(
            "SELECT count(*) FROM subagent_packets WHERE state = 'planned' "
            "AND issue_id = 'INFRA-race'"
        )
    )
    assert planned_count == 1
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = "
                "'subagent_packet.reserved'"
            )
        )
        == 1
    )


def test_reserve_counts_only_reserved_rows_for_the_cell(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-215: active_children() -- the scope reserve() enforces the
    six-child cap against -- counts only rows truly ``reserved`` for
    the one cell asked about. A ``planned`` row (never reserved), and
    every terminal/returned state a settled or reviewed packet can
    reach (``returned``, ``accepted``, ``failed``, ``rejected``), do
    not count; nor does another cell's ``reserved`` row."""

    reserved_packet = create(packets, issue_id="INFRA-215-reserved")
    packets.reserve(
        reserved_packet.packet_id, session_id=SESSION_A, tool_use_id="r-reserved"
    )

    create(packets, issue_id="INFRA-215-planned")  # left planned

    returned_packet = create(packets, issue_id="INFRA-215-returned")
    packets.reserve(
        returned_packet.packet_id, session_id=SESSION_A, tool_use_id="r-returned"
    )
    packets.settle(
        returned_packet.packet_id, outcome="completed", tool_use_id="r-returned"
    )

    accepted_packet = create(packets, issue_id="INFRA-215-accepted")
    packets.reserve(
        accepted_packet.packet_id, session_id=SESSION_A, tool_use_id="r-accepted"
    )
    packets.settle(
        accepted_packet.packet_id, outcome="completed", tool_use_id="r-accepted"
    )
    packets.accept(accepted_packet.packet_id, evidence={"diff": "ok"})

    failed_packet = create(packets, issue_id="INFRA-215-failed")
    packets.reserve(
        failed_packet.packet_id, session_id=SESSION_A, tool_use_id="r-failed"
    )
    packets.settle(failed_packet.packet_id, outcome="failed", tool_use_id="r-failed")

    rejected_packet = create(packets, issue_id="INFRA-215-rejected")
    packets.reserve(
        rejected_packet.packet_id, session_id=SESSION_A, tool_use_id="r-rejected"
    )
    packets.reject(rejected_packet.packet_id, reason="scope drift")

    assert packets.active_children("cell-demo") == 1

    # A second cell, on a DIFFERENT project -- ``project_cells`` allows
    # only one ACTIVE cell per project at a time
    # (``one_active_cell_per_project``), so this cell cannot share
    # "demo" with the default active cell seeded above.
    seed_active_cell(
        database,
        session_id=SESSION_B,
        cell_id="cell-other",
        project_key="demo-other",
    )
    other_cell_packet = packets.create(
        issue_id="INFRA-215-other-cell",
        project_key="demo-other",
        cell_id="cell-other",
        session_id=SESSION_B,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/other.py",),
        worktree="/work/other",
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )
    packets.reserve(
        other_cell_packet.packet_id, session_id=SESSION_B, tool_use_id="r-other-cell"
    )

    # Neither cell's count is disturbed by the other's reserved row.
    assert packets.active_children("cell-demo") == 1
    assert packets.active_children("cell-other") == 1
    assert packets.active_children("cell-does-not-exist") == 0


def test_reserve_refuses_incomplete_dependencies_then_succeeds(
    packets: SubagentPackets,
) -> None:
    dependency = create(packets, issue_id="INFRA-186-dep")
    dependent = create(
        packets, issue_id="INFRA-186", depends_on=(dependency.packet_id,)
    )

    with pytest.raises(PacketRefused):
        packets.reserve(
            dependent.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
        )

    reserved_dep = packets.reserve(
        dependency.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.settle(
        reserved_dep.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
    )
    packets.accept(reserved_dep.packet_id, evidence={"diff_scope": ["foo.py"]})

    reserved_dependent = packets.reserve(
        dependent.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_B
    )
    assert reserved_dependent.state == "reserved"


def test_reserve_guard_runs_on_the_reservation_connection_before_the_cas(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-274 correction packet 4: ``guard`` is called on the very
    connection ``reserve`` opened its ``BEGIN IMMEDIATE`` on, so a
    caller can prove an authoritative predicate (like the parent's
    execution identity) atomically with the CAS. Proven here by having
    the guard itself read a row through the connection it was given."""

    packet = create(packets)
    seen: list[bool] = []

    def guard(connection):  # sqlite3.Connection
        # The guard's connection is a real, live, in-transaction
        # handle -- it can read the very row ``reserve`` is about to
        # transition.
        row = connection.execute(
            "SELECT state FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()
        seen.append(str(row["state"]) == "planned")
        return None

    reserved = packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A, guard=guard
    )

    assert seen == [True]
    assert reserved.state == "reserved"


def test_reserve_guard_refusal_rolls_back_with_zero_writes(
    packets: SubagentPackets, database: Database
) -> None:
    """A guard refusal raises the same ``PacketRefused`` shape as every
    other reservation refusal, and leaves the packet completely
    untouched -- no state change, no ``tool_use_id``, no reserved-blob
    snapshot, and no ``subagent_packet.reserved`` event."""

    packet = create(packets)

    with pytest.raises(PacketRefused, match="scope_required: issue_terminal"):
        packets.reserve(
            packet.packet_id,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            guard=lambda connection: "scope_required: issue_terminal",
        )

    row = database.execute(
        "SELECT state, tool_use_id, reserved_blobs_json FROM subagent_packets "
        "WHERE packet_id = ?",
        (packet.packet_id,),
    ).fetchone()
    assert str(row["state"]) == "planned"
    assert row["tool_use_id"] is None
    assert row["reserved_blobs_json"] is None
    assert events_of(database, "subagent_packet.reserved") == []


def test_reserve_guard_runs_after_dependency_and_measurement_checks_pass(
    packets: SubagentPackets, database: Database
) -> None:
    """The guard is the last gate before the CAS: an incomplete
    dependency still refuses before the guard is ever consulted."""

    dependency = create(packets, issue_id="INFRA-186-guard-dep")
    dependent = create(
        packets,
        issue_id="INFRA-186-guard-dependent",
        depends_on=(dependency.packet_id,),
    )
    calls: list[bool] = []

    with pytest.raises(PacketRefused, match="is not accepted"):
        packets.reserve(
            dependent.packet_id,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            guard=lambda connection: calls.append(True) or None,
        )

    assert calls == []


def test_reserve_after_runs_on_the_reservation_connection_after_the_cas(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-338: ``after`` runs on the SAME connection, after the CAS
    and its ``subagent_packet.reserved`` event have already run but
    still inside the one open transaction -- it can see the packet as
    already ``reserved`` and the event as already journaled, and
    whatever it writes there commits together with them."""

    packet = create(packets)
    seen_state: list[str] = []
    seen_event_count: list[int] = []

    def after(connection):  # sqlite3.Connection
        row = connection.execute(
            "SELECT state FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()
        seen_state.append(str(row["state"]))
        seen_event_count.append(
            connection.execute(
                "SELECT COUNT(*) AS n FROM events "
                "WHERE event_type = 'subagent_packet.reserved' "
                "AND aggregate_id = ?",
                (packet.packet_id,),
            ).fetchone()["n"]
        )

    reserved = packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A, after=after
    )

    assert seen_state == ["reserved"]
    assert seen_event_count == [1]
    assert reserved.state == "reserved"


def test_reserve_after_is_never_called_on_a_guard_refusal(
    packets: SubagentPackets,
) -> None:
    packet = create(packets)
    calls: list[bool] = []

    with pytest.raises(PacketRefused):
        packets.reserve(
            packet.packet_id,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            guard=lambda connection: "refused",
            after=lambda connection: calls.append(True),
        )

    assert calls == []


def test_reserve_after_failure_rolls_back_the_whole_transaction(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-338 (item C): a scheduling-facts write done from ``after``
    commits atomically WITH the reservation -- proven here by having
    ``after`` perform its own durable write (mirroring
    ``DispatchMetrics.close_window_in`` closing a dispatch window on
    the same connection) and then raise: the CAS, the
    ``subagent_packet.reserved`` event, AND the write ``after``
    already made must all roll back together, exactly as if none of
    it had ever run. ``PacketAdmission`` never lets a real caller see
    this -- it always wraps its own ``after`` body in
    ``contextlib.suppress`` -- but ``reserve`` itself makes no such
    promise: an ``after`` that does not protect itself gets the full
    transaction it asked to join, failures included."""

    packet = create(packets)

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO dispatch_windows("
            "window_id, schema_version, project_key, cell_id, session_id, "
            "opened_at, opened_by) VALUES ('win-1', 1, 'demo', 'cell-demo', "
            f"'{SESSION_A}', '2026-08-30T12:00:00+00:00', 'child.completed')"
        )

    def after(connection):  # sqlite3.Connection
        connection.execute(
            "UPDATE dispatch_windows SET closed_at = '2026-08-30T12:05:00+00:00' "
            "WHERE window_id = 'win-1'"
        )
        raise RuntimeError("simulated crash inside after")

    with pytest.raises(RuntimeError, match="simulated crash inside after"):
        packets.reserve(
            packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A, after=after
        )

    row = database.execute(
        "SELECT state, tool_use_id FROM subagent_packets WHERE packet_id = ?",
        (packet.packet_id,),
    ).fetchone()
    assert str(row["state"]) == "planned"
    assert row["tool_use_id"] is None
    assert events_of(database, "subagent_packet.reserved") == []
    window_row = database.execute(
        "SELECT closed_at FROM dispatch_windows WHERE window_id = 'win-1'"
    ).fetchone()
    assert window_row["closed_at"] is None


def test_settle_maps_outcomes_and_requires_the_reserving_tool_use_id(
    packets: SubagentPackets, database: Database
) -> None:
    completed = create(packets, issue_id="INFRA-186-a")
    failed = create(packets, issue_id="INFRA-186-b")
    capped = create(packets, issue_id="INFRA-186-c")
    for packet in (completed, failed, capped):
        packets.reserve(
            packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
        )

    settled_completed = packets.settle(
        completed.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
    )
    settled_failed = packets.settle(
        failed.packet_id, outcome="failed", tool_use_id=TOOL_USE_A
    )
    settled_capped = packets.settle(
        capped.packet_id, outcome="capped", tool_use_id=TOOL_USE_A
    )

    assert settled_completed.state == "returned"
    assert settled_failed.state == "failed"
    assert settled_capped.state == "failed"
    assert events_of(database, "subagent_packet.returned") == [
        completed.packet_id
    ]


def test_settle_refuses_a_mismatched_tool_use_id(
    packets: SubagentPackets,
) -> None:
    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )

    with pytest.raises(PacketRefused):
        packets.settle(
            packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_B
        )
    assert packets.get(packet.packet_id).state == "reserved"


def test_settle_is_exactly_once(packets: SubagentPackets) -> None:
    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    with pytest.raises(PacketRefused):
        packets.settle(
            packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
        )


def test_settle_by_invocation_in_settles_the_exact_reserved_packet(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-359 (7.4): ``settle_by_invocation_in`` finds the packet by
    the exact ``(session_id, tool_use_id)`` pair and runs the SAME
    settlement body ``settle`` runs -- proven here by an identical
    ``subagent_packet.returned`` event/payload shape and identical
    ``returned_blobs_json``/state outcome to the ``settle`` path."""

    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )

    with database.transaction() as connection:
        settled_id = packets.settle_by_invocation_in(
            connection,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            outcome="completed",
        )

    assert settled_id == packet.packet_id
    settled = packets.get(packet.packet_id)
    assert settled.state == "returned"
    assert settled.returned_blobs is not None
    assert events_of(database, "subagent_packet.returned") == [packet.packet_id]
    payloads = event_payloads(database, "subagent_packet.returned")
    assert payloads == [
        {
            "outcome": "completed",
            "tool_use_id": TOOL_USE_A,
            "measured_files": len(settled.returned_blobs),
        }
    ]


def test_settle_by_invocation_in_is_a_replay_safe_no_op_with_zero_writes(
    packets: SubagentPackets, database: Database
) -> None:
    """No ``reserved`` packet carries this exact ``(session_id,
    tool_use_id)`` pair -- never reserved, a foreign session, a foreign
    invocation, or already settled -- so this is a genuine replay
    no-op: ``None`` back, and not one row or event moves."""

    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    with database.transaction() as connection:
        # Already settled: no ``reserved`` row carries TOOL_USE_A any
        # more.
        assert (
            packets.settle_by_invocation_in(
                connection,
                session_id=SESSION_A,
                tool_use_id=TOOL_USE_A,
                outcome="completed",
            )
            is None
        )
        # Never reserved at all.
        assert (
            packets.settle_by_invocation_in(
                connection,
                session_id=SESSION_A,
                tool_use_id="tool-use-never-reserved",
                outcome="completed",
            )
            is None
        )
        # A foreign session naming the same invocation id.
        assert (
            packets.settle_by_invocation_in(
                connection,
                session_id=SESSION_B,
                tool_use_id=TOOL_USE_A,
                outcome="completed",
            )
            is None
        )

    assert row_snapshot(database, packet.packet_id) == before_row
    assert all_event_rows(database) == before_events


def test_settle_by_invocation_in_boundary_violation_matches_settle(
    database: Database,
) -> None:
    """A boundary violation through ``settle_by_invocation_in`` raises
    ``PacketBoundaryViolation`` exactly as ``settle`` does (INFRA-359,
    correction 9ed4d43f, P3) -- same typed exception (a ``PacketRefused``
    subclass), same message shape. Unlike ``settle`` (which owns its
    own top-level transaction and lets the boundary event commit
    before raising outside it), ``settle_by_invocation_in`` runs on
    the CALLER's own open connection: when the caller's transaction
    rolls back after this raises (the ordinary, expected shape -- see
    ``test_settle_by_invocation_in_boundary_violation_rolls_back_with_caller_transaction``
    below), nothing at all commits, including the boundary event --
    the whole caller transaction (e.g. an execution's own completion
    write plus this settlement) fails closed together rather than
    partially."""

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(
            {ALLOWED_FILE, "tests/test_config.py"}
        ),
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    with (
        pytest.raises(PacketBoundaryViolation, match="out-of-claim") as excinfo,
        database.transaction() as connection,
    ):
        packets.settle_by_invocation_in(
            connection,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            outcome="completed",
        )
    assert isinstance(excinfo.value, PacketRefused)

    assert packets.get(packet.packet_id).state == "reserved"
    assert row_snapshot(database, packet.packet_id) == before_row
    assert all_event_rows(database) == before_events


def test_settle_by_invocation_in_boundary_violation_rolls_back_with_caller_transaction(
    database: Database,
) -> None:
    """A caller that writes its OWN row on the same connection before
    calling ``settle_by_invocation_in`` sees that write rolled back
    too when the settlement it triggers is a boundary violation --
    proving the two are genuinely one atomic unit, not two independent
    commits."""

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(
            {ALLOWED_FILE, "tests/test_config.py"}
        ),
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    before_events = all_event_rows(database)

    events = EventStore(database)
    with (
        pytest.raises(PacketBoundaryViolation, match="out-of-claim"),
        database.transaction() as connection,
    ):
        events.append(
            connection,
            EventInput(
                event_type="lead_child.completed",
                aggregate_type="lead_child",
                aggregate_id=SESSION_A,
                payload={"tool_use_id": TOOL_USE_A},
            ),
        )
        packets.settle_by_invocation_in(
            connection,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            outcome="completed",
        )

    # The caller's own ``lead_child.completed`` write never commits
    # either -- proof the two writes share one transaction.
    assert events_of(database, "lead_child.completed") == []
    assert all_event_rows(database) == before_events
    assert packets.get(packet.packet_id).state == "reserved"


def test_quarantine_by_invocation_in_quarantines_the_exact_reserved_packet(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-359 (correction 138928fb, P3/8.4): ``quarantine_by_invocation_in``
    finds the ``reserved`` packet by the exact ``(session_id,
    tool_use_id)`` pair, CASes it straight to ``failed`` with no
    measurement (``returned_blobs`` stays ``NULL``, exactly like an
    ordinary ``failed`` settlement), and journals one
    ``subagent_packet.quarantined`` event whose payload carries the
    offending paths recovered from a boundary-violation-shaped
    ``reason``."""

    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    reason = (
        f"packet {packet.packet_id!r} settle refused: out-of-claim paths "
        "changed outside allowed_files: ['bad/path.py']"
    )

    with database.transaction() as connection:
        quarantined_id = packets.quarantine_by_invocation_in(
            connection,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            reason=reason,
        )

    assert quarantined_id == packet.packet_id
    quarantined = packets.get(packet.packet_id)
    assert quarantined.state == "failed"
    assert quarantined.returned_blobs is None
    assert events_of(database, "subagent_packet.quarantined") == [packet.packet_id]
    payloads = event_payloads(database, "subagent_packet.quarantined")
    assert payloads == [
        {
            "packet_id": packet.packet_id,
            "session_id": SESSION_A,
            "tool_use_id": TOOL_USE_A,
            "reason": reason,
            "offending_paths": ["bad/path.py"],
        }
    ]


def test_quarantine_by_invocation_in_omits_offending_paths_when_absent(
    packets: SubagentPackets, database: Database
) -> None:
    """A ``reason`` that does not carry the boundary-violation
    "allowed_files: [...]" shape simply has nothing to extract -- the
    event's payload has no ``offending_paths`` key at all, never an
    empty list or an error."""

    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    with database.transaction() as connection:
        quarantined_id = packets.quarantine_by_invocation_in(
            connection,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            reason="operator quarantine: stale invocation",
        )

    assert quarantined_id == packet.packet_id
    payloads = event_payloads(database, "subagent_packet.quarantined")
    assert payloads == [
        {
            "packet_id": packet.packet_id,
            "session_id": SESSION_A,
            "tool_use_id": TOOL_USE_A,
            "reason": "operator quarantine: stale invocation",
        }
    ]


def test_quarantine_by_invocation_in_is_a_replay_safe_no_op_with_zero_writes(
    packets: SubagentPackets, database: Database
) -> None:
    """No ``reserved`` packet carries this exact ``(session_id,
    tool_use_id)`` pair -- never reserved, a foreign invocation, or
    already quarantined/settled -- so this is a genuine replay no-op:
    ``None`` back, and not one row or event moves."""

    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    with database.transaction() as connection:
        packets.quarantine_by_invocation_in(
            connection,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            reason="first quarantine",
        )

    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    with database.transaction() as connection:
        # Already quarantined: no ``reserved`` row carries TOOL_USE_A
        # any more.
        assert (
            packets.quarantine_by_invocation_in(
                connection,
                session_id=SESSION_A,
                tool_use_id=TOOL_USE_A,
                reason="replayed quarantine",
            )
            is None
        )
        # Never reserved at all.
        assert (
            packets.quarantine_by_invocation_in(
                connection,
                session_id=SESSION_A,
                tool_use_id="tool-use-never-reserved",
                reason="replayed quarantine",
            )
            is None
        )

    assert row_snapshot(database, packet.packet_id) == before_row
    assert all_event_rows(database) == before_events


def test_quarantine_by_invocation_in_never_touches_a_foreign_session_or_packet(
    packets: SubagentPackets, database: Database
) -> None:
    """A quarantine call naming a foreign session, or the RIGHT
    invocation id bound to a DIFFERENT packet, never touches any
    packet other than the exact ``(session_id, tool_use_id)`` match --
    proven here with a second, genuinely reserved packet in a foreign
    session that must stay untouched."""

    packet = create(packets, issue_id="INFRA-186-a")
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    seed_active_cell(
        database,
        session_id=SESSION_B,
        cell_id="cell-foreign",
        project_key="foreign",
    )
    foreign_packet = packets.create(
        issue_id="INFRA-186-b",
        project_key="foreign",
        cell_id="cell-foreign",
        session_id=SESSION_B,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/bar.py",),
        worktree="/work/foreign",
        depends_on=(),
        red_test="tests/test_bar.py::test_red",
        verification=("uv run pytest tests/test_bar.py -q",),
        invariants="never touch foo.py",
        resource_note="single worker",
    )
    packets.reserve(
        foreign_packet.packet_id, session_id=SESSION_B, tool_use_id=TOOL_USE_A
    )

    before_a = row_snapshot(database, packet.packet_id)
    before_foreign = row_snapshot(database, foreign_packet.packet_id)
    before_events = all_event_rows(database)

    with database.transaction() as connection:
        # Right invocation id, WRONG session -- must not reach into
        # SESSION_A's packet.
        assert (
            packets.quarantine_by_invocation_in(
                connection,
                session_id=SESSION_B,
                tool_use_id=TOOL_USE_B,
                reason="foreign session, unbound invocation",
            )
            is None
        )

    assert row_snapshot(database, packet.packet_id) == before_a
    assert row_snapshot(database, foreign_packet.packet_id) == before_foreign
    assert all_event_rows(database) == before_events

    with database.transaction() as connection:
        quarantined_id = packets.quarantine_by_invocation_in(
            connection,
            session_id=SESSION_B,
            tool_use_id=TOOL_USE_A,
            reason="genuine foreign-session quarantine",
        )

    assert quarantined_id == foreign_packet.packet_id
    assert row_snapshot(database, packet.packet_id) == before_a
    assert packets.get(foreign_packet.packet_id).state == "failed"


def row_snapshot(database: Database, packet_id: str) -> dict[str, object]:
    """Every durable column of one packet's row, as a plain dict."""

    row = database.execute(
        "SELECT * FROM subagent_packets WHERE packet_id = ?",
        (packet_id,),
    ).fetchone()
    assert row is not None
    return dict(row)


def all_event_rows(database: Database) -> list[tuple[str, str, str]]:
    """Every durable event as ``(event_type, aggregate_id,
    payload_json)`` -- used to prove a refused/no-op transition
    journaled NOTHING new."""

    rows = database.execute(
        "SELECT event_type, aggregate_id, payload_json FROM events "
        "ORDER BY sequence ASC"
    ).fetchall()
    return [
        (str(row["event_type"]), str(row["aggregate_id"]), str(row["payload_json"]))
        for row in rows
    ]


def test_accept_stores_evidence_and_is_terminal(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    evidence = {"diff_scope": ["foo.py"], "red_green": "tests/test_foo.py"}
    accepted = packets.accept(packet.packet_id, evidence=evidence)

    assert accepted.state == "accepted"
    assert accepted.evidence == evidence
    assert packets.get(packet.packet_id).evidence == evidence
    assert events_of(database, "subagent_packet.accepted") == [packet.packet_id]

    with pytest.raises(PacketRefused):
        packets.accept(packet.packet_id, evidence=evidence)
    with pytest.raises(PacketRefused):
        packets.reject(packet.packet_id, reason="too late")


def test_accept_never_journals_evidence_values(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)
    packets.accept(
        packet.packet_id,
        evidence={"prompt": "do not leak this model output text"},
    )

    row = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'subagent_packet.accepted' AND aggregate_id = ?",
        (packet.packet_id,),
    ).fetchone()
    assert "do not leak this model output text" not in str(row["payload_json"])


def test_reject_from_returned(packets: SubagentPackets, database: Database) -> None:
    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    rejected = packets.reject(packet.packet_id, reason="wrong scope")

    assert rejected.state == "rejected"
    assert events_of(database, "subagent_packet.rejected") == [packet.packet_id]


def test_reject_from_reserved(packets: SubagentPackets) -> None:
    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )

    rejected = packets.reject(packet.packet_id, reason="scope creep")

    assert rejected.state == "rejected"


def test_reject_refuses_from_planned(packets: SubagentPackets) -> None:
    packet = create(packets)

    with pytest.raises(PacketRefused):
        packets.reject(packet.packet_id, reason="too soon")


def test_accept_emits_released_once_every_dependency_is_accepted(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-253: a planned dependent is only surfaced as released once
    the LAST outstanding dependency's own accept() completes -- not
    while another dependency is still unaccepted."""

    dependency_a = create(
        packets, allowed_files=("src/hermes_orchestrator/a.py",)
    )
    dependency_b = create(
        packets, allowed_files=("src/hermes_orchestrator/b.py",)
    )
    dependent = create(
        packets,
        allowed_files=("src/hermes_orchestrator/c.py",),
        depends_on=(dependency_a.packet_id, dependency_b.packet_id),
    )

    packets.reserve(
        dependency_a.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.settle(
        dependency_a.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
    )
    packets.accept(dependency_a.packet_id, evidence={"diff_scope": ["a.py"]})

    # dependency_b is still unaccepted -- the dependent is not released.
    assert events_of(database, "subagent_packet.released") == []
    assert packets.released_planned("cell-demo") == ()
    assert packets.released_dependents(dependency_a.packet_id) == ()

    packets.reserve(
        dependency_b.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_B
    )
    packets.settle(
        dependency_b.packet_id, outcome="completed", tool_use_id=TOOL_USE_B
    )
    packets.accept(dependency_b.packet_id, evidence={"diff_scope": ["b.py"]})

    assert events_of(database, "subagent_packet.released") == [
        dependent.packet_id
    ]
    row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'subagent_packet.released' AND aggregate_id = ?",
        (dependent.packet_id,),
    ).fetchone()
    payload = json.loads(str(row["payload_json"]))
    assert payload["released_by"] == dependency_b.packet_id
    assert payload["issue_id"] == dependent.issue_id
    assert set(payload["depends_on"]) == {
        dependency_a.packet_id,
        dependency_b.packet_id,
    }

    released = packets.released_planned("cell-demo")
    assert [packet.packet_id for packet in released] == [dependent.packet_id]
    # A repeated read is stable -- purely a query, no side effects.
    assert packets.released_planned("cell-demo") == released
    assert packets.released_dependents(dependency_b.packet_id) == released


def test_released_planned_excludes_no_dependency_and_non_planned_packets(
    packets: SubagentPackets,
) -> None:
    independent = create(
        packets, allowed_files=("src/hermes_orchestrator/free.py",)
    )
    dependency = create(
        packets, allowed_files=("src/hermes_orchestrator/dep.py",)
    )
    dependent = create(
        packets,
        allowed_files=("src/hermes_orchestrator/dependent.py",),
        depends_on=(dependency.packet_id,),
    )

    # Before the dependency accepts, nothing is released.
    assert packets.released_planned("cell-demo") == ()

    packets.reserve(
        dependency.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.settle(
        dependency.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
    )
    packets.accept(dependency.packet_id, evidence={"diff_scope": ["dep.py"]})

    released = packets.released_planned("cell-demo")
    released_ids = [packet.packet_id for packet in released]
    assert released_ids == [dependent.packet_id]
    # A dependency-free planned packet was always launchable -- never
    # "released" by anything.
    assert independent.packet_id not in released_ids

    # Once the dependent leaves ``planned`` (here, by reserving), the
    # sweep read no longer surfaces it.
    packets.reserve(
        dependent.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_B
    )
    assert packets.released_planned("cell-demo") == ()


def test_expire_orphans_expires_a_proven_orphan_and_preserves_a_live_one(
    packets: SubagentPackets, database: Database
) -> None:
    orphan = create(packets, issue_id="INFRA-186-orphan")
    live = create(packets, issue_id="INFRA-186-live")
    packets.reserve(
        orphan.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.reserve(live.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_B)

    expired = packets.expire_orphans(live_tool_use_ids=frozenset({TOOL_USE_B}))

    assert [packet.packet_id for packet in expired] == [orphan.packet_id]
    assert packets.get(orphan.packet_id).state == "failed"
    assert packets.get(live.packet_id).state == "reserved"
    assert events_of(database, "subagent_packet.failed") == [orphan.packet_id]


def test_for_issue_lists_only_that_issues_packets(
    packets: SubagentPackets,
) -> None:
    a1 = create(packets, issue_id="INFRA-186-a")
    a2 = create(packets, issue_id="INFRA-186-a")
    create(packets, issue_id="INFRA-186-b")

    found = packets.for_issue("INFRA-186-a")

    assert [packet.packet_id for packet in found] == [a1.packet_id, a2.packet_id]


# --- INFRA-194: reservation and settlement carry a measured binding to
# the work actually performed (execution provenance). ---


def test_reserve_stores_measured_blobs_including_absent_sentinel(
    database: Database,
) -> None:
    present_path = "/work/demo/present.py"
    content = b"print('hello')"

    def read_file(path: Path) -> bytes | None:
        if str(path) == present_path:
            return content
        return None

    packets = SubagentPackets(
        database, events=EventStore(database), now=lambda: NOW, read_file=read_file
    )
    packet = create(packets, allowed_files=("present.py", "missing.py"))

    reserved = packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )

    assert reserved.reserved_blobs == {
        "present.py": hashlib.sha256(content).hexdigest(),
        "missing.py": "absent",
    }
    assert packets.get(packet.packet_id).reserved_blobs == reserved.reserved_blobs


def test_reserve_refuses_when_measurement_raises_and_leaves_packet_planned(
    database: Database,
) -> None:
    def read_file(path: Path) -> bytes | None:
        raise OSError("worktree unreadable")

    packets = SubagentPackets(
        database, events=EventStore(database), now=lambda: NOW, read_file=read_file
    )
    packet = create(packets)

    with pytest.raises(PacketRefused):
        packets.reserve(
            packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
        )

    reloaded = packets.get(packet.packet_id)
    assert reloaded.state == "planned"
    assert reloaded.reserved_blobs is None


def test_completed_settle_stores_returned_blobs_reflecting_changed_content(
    database: Database,
) -> None:
    path_str = "/work/demo/present.py"
    state = {"content": b"before"}

    def read_file(path: Path) -> bytes | None:
        if str(path) == path_str:
            return state["content"]
        return None

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        read_file=read_file,
        changed_paths=lambda worktree: frozenset({"present.py"}),
    )
    packet = create(packets, allowed_files=("present.py",))
    reserved = packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    assert reserved.reserved_blobs == {
        "present.py": hashlib.sha256(b"before").hexdigest()
    }

    state["content"] = b"after"
    settled = packets.settle(
        packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
    )

    assert settled.returned_blobs == {
        "present.py": hashlib.sha256(b"after").hexdigest()
    }
    assert settled.returned_blobs != settled.reserved_blobs


def test_completed_settle_refuses_when_measurement_raises_and_leaves_reserved(
    database: Database,
) -> None:
    calls = {"n": 0}

    def read_file(path: Path) -> bytes | None:
        calls["n"] += 1
        if calls["n"] == 1:
            return b"ok"
        raise OSError("worktree unreadable")

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        read_file=read_file,
        changed_paths=lambda worktree: frozenset(
            {"src/hermes_orchestrator/foo.py"}
        ),
    )
    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )

    with pytest.raises(PacketRefused):
        packets.settle(
            packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
        )

    reloaded = packets.get(packet.packet_id)
    assert reloaded.state == "reserved"
    assert reloaded.returned_blobs is None


def test_failed_settle_leaves_returned_blobs_none(
    packets: SubagentPackets,
) -> None:
    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )

    settled = packets.settle(
        packet.packet_id, outcome="failed", tool_use_id=TOOL_USE_A
    )

    assert settled.state == "failed"
    assert settled.returned_blobs is None


def test_legacy_rows_without_provenance_load_as_none(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)
    packets.accept(packet.packet_id, evidence={"diff_scope": ["foo.py"]})

    with database.transaction() as connection:
        connection.execute(
            "UPDATE subagent_packets SET reserved_blobs_json = NULL, "
            "returned_blobs_json = NULL WHERE packet_id = ?",
            (packet.packet_id,),
        )

    reloaded = packets.get(packet.packet_id)
    assert reloaded.reserved_blobs is None
    assert reloaded.returned_blobs is None


def test_handoff_summary_contains_no_blob_values(
    packets: SubagentPackets,
) -> None:
    packet = create(packets)
    packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    summary = packets.handoff_summary(packet.issue_id)

    rendered = json.dumps(summary)
    assert "reserved_blobs" not in rendered
    assert "returned_blobs" not in rendered


# --- INFRA-215: optional package_hash linkage -------------------------------


def test_create_persists_and_exposes_the_package_hash(
    packets: SubagentPackets,
) -> None:
    packet = create_with(packets, package_hash="a" * 64)

    assert packet.package_hash == "a" * 64
    assert packets.get(packet.packet_id).package_hash == "a" * 64


def test_create_without_package_hash_reads_none(
    packets: SubagentPackets,
) -> None:
    packet = create(packets)

    assert packet.package_hash is None
    assert packets.get(packet.packet_id).package_hash is None


def create_with(
    packets: SubagentPackets, *, package_hash: str | None
) -> SubagentPacket:
    return packets.create(
        issue_id="INFRA-186",
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_A,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree="/work/demo",
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
        package_hash=package_hash,
    )


# --- INFRA-256: settle()/accept() fail closed on out-of-claim worktree
# changes -- the incident was packet 9ef6e64a returning while its
# worktree also modified tests/test_config.py, which was outside its
# allowed_files_json; the old _measure() only ever looked at
# allowed_files, so the extra path was silently invisible. ---

ALLOWED_FILE = "src/hermes_orchestrator/foo.py"


def test_settle_refuses_an_out_of_claim_modified_file_with_exact_paths_and_durable_evidence(  # noqa: E501
    database: Database,
) -> None:
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(
            {ALLOWED_FILE, "tests/test_config.py"}
        ),
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    with pytest.raises(PacketBoundaryViolation) as excinfo:
        packets.settle(
            packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
        )
    assert isinstance(excinfo.value, PacketRefused)

    message = str(excinfo.value)
    assert packet.packet_id in message
    assert "settle" in message
    assert "tests/test_config.py" in message
    # The allowed file is never named as offending.
    assert ALLOWED_FILE not in message.split("out-of-claim")[1]

    reloaded = packets.get(packet.packet_id)
    assert reloaded.state == "reserved"
    assert reloaded.returned_blobs is None

    violations = boundary_violation_events(database, packet.packet_id)
    assert len(violations) == 1
    assert violations[0]["transition"] == "settle"
    assert violations[0]["offending_paths"] == ["tests/test_config.py"]
    assert violations[0]["allowed_files_count"] == 1
    # No settlement event was journaled -- the refusal is total.
    assert events_of(database, "subagent_packet.returned") == []
    assert events_of(database, "subagent_packet.failed") == []


def test_settle_refuses_an_out_of_claim_added_file(database: Database) -> None:
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset({ALLOWED_FILE, "tests/new_stray.py"}),
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    with pytest.raises(PacketBoundaryViolation) as excinfo:
        packets.settle(
            packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
        )

    assert "tests/new_stray.py" in str(excinfo.value)
    assert packets.get(packet.packet_id).state == "reserved"
    violations = boundary_violation_events(database, packet.packet_id)
    assert violations[0]["offending_paths"] == ["tests/new_stray.py"]


def test_settle_refuses_an_out_of_claim_deleted_file(database: Database) -> None:
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(
            {ALLOWED_FILE, "tests/gone_stray.py"}
        ),
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    with pytest.raises(PacketBoundaryViolation) as excinfo:
        packets.settle(
            packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
        )

    assert "tests/gone_stray.py" in str(excinfo.value)
    assert packets.get(packet.packet_id).state == "reserved"
    violations = boundary_violation_events(database, packet.packet_id)
    assert violations[0]["offending_paths"] == ["tests/gone_stray.py"]


def test_settle_refuses_an_out_of_claim_renamed_file_reporting_both_names(
    database: Database,
) -> None:
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(
            {ALLOWED_FILE, "tests/test_config.py", "tests/test_config_renamed.py"}
        ),
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    with pytest.raises(PacketBoundaryViolation) as excinfo:
        packets.settle(
            packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
        )

    message = str(excinfo.value)
    assert "tests/test_config.py" in message
    assert "tests/test_config_renamed.py" in message
    assert packets.get(packet.packet_id).state == "reserved"
    violations = boundary_violation_events(database, packet.packet_id)
    assert violations[0]["offending_paths"] == [
        "tests/test_config.py",
        "tests/test_config_renamed.py",
    ]


def test_settle_succeeds_when_every_changed_path_is_allowed(
    database: Database,
) -> None:
    """Allowed-only changes settle and accept exactly as today: the
    returned snapshot is measured for the changed-and-allowed
    intersection only."""

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset({ALLOWED_FILE}),
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    settled = packets.settle(
        packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
    )

    assert settled.state == "returned"
    # The default read_file finds nothing on real disk at this fake
    # worktree -- "absent" proves the allowed file WAS measured.
    assert settled.returned_blobs == {ALLOWED_FILE: "absent"}
    assert boundary_violation_events(database, packet.packet_id) == []


def test_settle_succeeds_with_the_empty_change_set(database: Database) -> None:
    """Requirement 4: allowed-only settlement includes the degenerate
    empty change set -- a child that touched nothing still settles."""

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    settled = packets.settle(
        packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
    )

    assert settled.state == "returned"
    assert settled.returned_blobs == {}


def test_settle_refuses_when_the_changed_paths_reader_raises_and_leaves_reserved(
    database: Database,
) -> None:
    def changed_paths(worktree: str) -> frozenset[str]:
        raise OSError("worktree unreadable")

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=changed_paths,
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    with pytest.raises(PacketRefused) as excinfo:
        packets.settle(
            packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A
        )
    # INFRA-359 (correction 9ed4d43f, P3): a reader/measurement failure
    # is never a boundary violation -- it stays the plain base type.
    assert not isinstance(excinfo.value, PacketBoundaryViolation)

    reloaded = packets.get(packet.packet_id)
    assert reloaded.state == "reserved"
    assert reloaded.returned_blobs is None
    assert boundary_violation_events(database, packet.packet_id) == []


def test_accept_refuses_when_an_out_of_claim_path_appears_after_return(
    database: Database,
) -> None:
    """INFRA-256: accept() re-derives the changed-path set instead of
    trusting the stored returned_blobs_json -- an out-of-claim path
    that only shows up after settle() (a late edit, or one the worktree
    reader could not see before) still refuses at acceptance."""

    stages = iter(
        [
            frozenset({ALLOWED_FILE}),
            frozenset({ALLOWED_FILE, "tests/test_config.py"}),
        ]
    )
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: next(stages),
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    with pytest.raises(PacketBoundaryViolation) as excinfo:
        packets.accept(packet.packet_id, evidence={"diff_scope": [ALLOWED_FILE]})
    assert isinstance(excinfo.value, PacketRefused)

    message = str(excinfo.value)
    assert packet.packet_id in message
    assert "accept" in message
    assert "tests/test_config.py" in message

    assert packets.get(packet.packet_id).state == "returned"
    violations = boundary_violation_events(database, packet.packet_id)
    assert len(violations) == 1
    assert violations[0]["transition"] == "accept"
    assert violations[0]["offending_paths"] == ["tests/test_config.py"]
    assert events_of(database, "subagent_packet.accepted") == []


def test_accept_refuses_on_a_blob_mismatch_after_return(database: Database) -> None:
    """The worktree changed after return (a further edit, or a
    revert) with no NEW out-of-claim path -- accept() still refuses
    because the live blob no longer matches what was recorded at
    settlement."""

    content = {"value": b"before"}

    def read_file(path: Path) -> bytes | None:
        if path.name == "foo.py":
            return content["value"]
        return None

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        read_file=read_file,
        changed_paths=lambda worktree: frozenset({ALLOWED_FILE}),
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    content["value"] = b"after"  # the worktree moved after the packet returned

    with pytest.raises(PacketRefused) as excinfo:
        packets.accept(packet.packet_id, evidence={"diff_scope": [ALLOWED_FILE]})
    # INFRA-359 (correction 9ed4d43f, P3): a blob mismatch is not an
    # out-of-claim path -- it stays the plain base type.
    assert not isinstance(excinfo.value, PacketBoundaryViolation)

    assert packet.packet_id in str(excinfo.value)
    assert packets.get(packet.packet_id).state == "returned"
    # A blob mismatch is not an out-of-claim path -- no boundary event.
    assert boundary_violation_events(database, packet.packet_id) == []
    assert events_of(database, "subagent_packet.accepted") == []


def test_accept_succeeds_when_the_live_set_equals_the_returned_set(
    database: Database,
) -> None:
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset({ALLOWED_FILE}),
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    accepted = packets.accept(
        packet.packet_id, evidence={"diff_scope": [ALLOWED_FILE]}
    )

    assert accepted.state == "accepted"
    assert events_of(database, "subagent_packet.accepted") == [packet.packet_id]


def test_accept_refuses_when_the_changed_paths_reader_raises(
    database: Database,
) -> None:
    calls = {"n": 0}

    def changed_paths(worktree: str) -> frozenset[str]:
        calls["n"] += 1
        if calls["n"] == 1:
            return frozenset({ALLOWED_FILE})
        raise OSError("worktree unreadable")

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=changed_paths,
    )
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    with pytest.raises(PacketRefused) as excinfo:
        packets.accept(packet.packet_id, evidence={"diff_scope": [ALLOWED_FILE]})
    assert not isinstance(excinfo.value, PacketBoundaryViolation)

    assert packets.get(packet.packet_id).state == "returned"


# --- INFRA-386: child-integration worktree cleanup hook ---------------------


def test_accept_requests_cleanup_for_a_live_lease_with_no_other_open_packet(
    database: Database,
) -> None:
    """An accepted packet whose worktree IS a live lease path, with no
    other open (planned/reserved/returned) packet still naming it,
    enqueues that lease's cleanup exactly once."""

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    leases = WorktreeLeases(database, EventStore(database))
    packets.worktree_leases = leases
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="INFRA-386",
            repo_path="/repo/demo",
            path="/work/lease-a",
            branch="feature/infra-386",
            remote="origin",
        )
    )
    packet = create(packets, issue_id="INFRA-386", worktree="/work/lease-a")
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    packets.accept(packet.packet_id, evidence={"diff_scope": []})

    assert leases.get(lease.lease_id).cleanup_requested_at is not None
    assert events_of(database, "worktree.cleanup_requested") == [lease.lease_id]
    assert events_of(database, "worktree.cleanup_candidate") == []


def test_accept_requests_nothing_when_another_open_packet_names_the_path(
    database: Database,
) -> None:
    """A checkout another open packet still names is never queued for
    reclamation out from under it."""

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    leases = WorktreeLeases(database, EventStore(database))
    packets.worktree_leases = leases
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="INFRA-386",
            repo_path="/repo/demo",
            path="/work/lease-b",
            branch="feature/infra-386",
            remote="origin",
        )
    )
    packet_a = create(packets, issue_id="INFRA-386", worktree="/work/lease-b")
    packets.reserve(
        packet_a.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )
    packets.settle(packet_a.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)
    # A second, still-open (``planned``) packet naming the SAME worktree.
    create(
        packets,
        issue_id="INFRA-386",
        worktree="/work/lease-b",
        allowed_files=("src/hermes_orchestrator/bar.py",),
    )

    packets.accept(packet_a.packet_id, evidence={"diff_scope": []})

    assert leases.get(lease.lease_id).cleanup_requested_at is None
    assert events_of(database, "worktree.cleanup_requested") == []
    assert events_of(database, "worktree.cleanup_candidate") == []


def test_accept_records_cleanup_candidate_for_a_non_lease_path(
    database: Database,
) -> None:
    """A worktree this ledger never registered as a lease (a scratch or
    child worktree) gets a durable ``worktree.cleanup_candidate`` event
    instead -- for S3's untracked-path inventory to reclaim later;
    nothing is deleted here."""

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    leases = WorktreeLeases(database, EventStore(database))
    packets.worktree_leases = leases
    packet = create(packets, issue_id="INFRA-386", worktree="/work/scratch-child")
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    packets.accept(packet.packet_id, evidence={"diff_scope": []})

    assert events_of(database, "worktree.cleanup_candidate") == [packet.packet_id]
    assert events_of(database, "worktree.cleanup_requested") == []
    payload = event_payloads(database, "worktree.cleanup_candidate")[0]
    assert payload == {
        "project_key": "demo",
        "issue_id": "INFRA-386",
        "path": "/work/scratch-child",
    }


def test_accept_records_cleanup_candidate_even_without_leases_injected(
    database: Database,
) -> None:
    """The candidate event needs no injected ``worktree_leases`` at all
    -- it is a plain durable event, not a lease-store write."""

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )
    packet = create(packets, issue_id="INFRA-386", worktree="/work/scratch-child")
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    accepted = packets.accept(packet.packet_id, evidence={"diff_scope": []})

    assert accepted.state == "accepted"
    assert events_of(database, "worktree.cleanup_candidate") == [packet.packet_id]


# --- INFRA-256: the default git-backed changed-path reader ------------------


def _run_git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True
    )


def test_git_changed_paths_parses_a_real_git_status(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(repo, "init", "-q")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "test")

    (repo / "a.py").write_text("base\n")
    (repo / "b.py").write_text("base2\n")
    (repo / "orig.py").write_text("origcontent\n")
    _run_git(repo, "add", "a.py", "b.py", "orig.py")
    _run_git(repo, "commit", "-q", "-m", "base")

    # unstaged modification
    (repo / "a.py").write_text("base\nmodified\n")
    # untracked new file
    (repo / "c.py").write_text("new\n")
    # staged add
    (repo / "d.py").write_text("staged_new\n")
    _run_git(repo, "add", "d.py")
    # unstaged deletion
    (repo / "b.py").unlink()
    # staged rename
    _run_git(repo, "mv", "orig.py", "renamed.py")

    changed = git_changed_paths(str(repo))

    assert changed == frozenset(
        {"a.py", "b.py", "c.py", "d.py", "renamed.py", "orig.py"}
    )


def test_git_changed_paths_parses_copy_records_with_status_renames_copies(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(repo, "init", "-q")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "test")

    # Distinctive, sizable content so git's similarity-based copy
    # detector actually pairs copy.py back to orig.py's pre-image
    # instead of treating it as an unrelated add.
    original_content = (
        "\n\n".join(f"def fn_{i}():\n    return {i}" for i in range(30)) + "\n"
    )
    (repo / "orig.py").write_text(original_content)
    _run_git(repo, "add", "orig.py")
    _run_git(repo, "commit", "-q", "-m", "base")

    # Modify orig.py in the worktree, then lay down copy.py holding
    # the ORIGINAL (pre-modification) content -- copy.py's content
    # matches orig.py's committed blob exactly, which is what lets
    # git's copy detector attribute copy.py's source back to orig.py.
    (repo / "orig.py").write_text(
        original_content + "\n\ndef added():\n    return 999\n"
    )
    (repo / "copy.py").write_text(original_content)
    _run_git(repo, "add", "-A")
    _run_git(repo, "config", "status.renames", "copies")
    _run_git(repo, "config", "diff.renames", "copies")

    def _porcelain_tokens() -> list[bytes]:
        completed = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
            ],
            check=True,
            capture_output=True,
        )
        parsed = completed.stdout.split(b"\x00")
        if parsed and parsed[-1] == b"":
            parsed.pop()
        return parsed

    tokens = _porcelain_tokens()
    has_copy_record = any(
        len(token) >= 2 and (token[0:1] == b"C" or token[1:2] == b"C")
        for token in tokens
    )
    if not has_copy_record:
        pytest.skip(
            "this git installation did not emit a porcelain 'C' (copy) "
            f"status record under status.renames=copies; raw tokens "
            f"were {tokens!r}"
        )

    # Honest precondition check: the real Git process emitted exactly
    # the plain-copy shape this regression targets -- one `C  ` record
    # for copy.py carrying orig.py as its single source token, plus
    # the independent `M  orig.py` record for orig.py's own worktree
    # modification.
    assert tokens == [
        b"C  copy.py",
        b"orig.py",
        b"M  orig.py",
    ], tokens

    changed = git_changed_paths(str(repo))

    assert changed == frozenset({"copy.py", "orig.py"})

    # Now push the copy record itself into a two-column shape (`CM`:
    # copied at the index, further modified in the worktree) by
    # editing copy.py after staging. This must still consume exactly
    # one source-path token -- not zero (dropping the source) and not
    # two (misparsing the following `M  orig.py` record's own path as
    # a second, bogus source).
    with (repo / "copy.py").open("a") as handle:
        handle.write("\n\n# trailing worktree edit\n")

    tokens = _porcelain_tokens()
    assert tokens == [
        b"CM copy.py",
        b"orig.py",
        b"M  orig.py",
    ], tokens

    changed = git_changed_paths(str(repo))

    assert changed == frozenset({"copy.py", "orig.py"})


def test_git_changed_paths_is_empty_for_a_missing_worktree(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"

    assert git_changed_paths(str(missing)) == frozenset()


def test_git_changed_paths_raises_when_the_directory_is_not_a_git_repository(
    tmp_path: Path,
) -> None:
    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()

    with pytest.raises(subprocess.CalledProcessError):
        git_changed_paths(str(not_a_repo))


# -- INFRA-371 correction db630835: the packet write boundary --------------


def _git_repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ("init", "-q"),
        ("config", "user.email", "sol@example.com"),
        ("config", "user.name", "Sol"),
    ):
        subprocess.run(("git", *args), cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(("git", "add", "-A"), cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ("git", "commit", "-q", "-m", "seed"), cwd=repo, check=True, capture_output=True
    )
    linked = tmp_path / "linked"
    subprocess.run(
        ("git", "worktree", "add", "-q", str(linked), "-b", "feature/linked"),
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return repo, linked


def _production_packets(database: Database) -> SubagentPackets:
    """A packet store on the PRODUCTION identity seam (the real
    ``compute_git_worktree_identity``), opting out of this module's
    autouse text double."""

    return SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )


def _create_at(packets: SubagentPackets, worktree: str) -> SubagentPacket:
    return packets.create(
        issue_id="INFRA-186",
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_A,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree=worktree,
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )


def test_create_establishes_the_typed_identity_from_the_live_checkout(
    database: Database, tmp_path: Path
) -> None:
    """The authoritative write boundary: ``create`` computes the minted
    ``wt:phys:<uuid>`` identity (correction 18656c91) ONCE from the
    live checkout -- reached here through a symlink alias -- stores it
    beside the raw ``worktree`` text (kept verbatim), and never
    recomputes it: after the alias is unlinked every read still returns
    the stored value."""

    _, linked = _git_repo_with_worktree(tmp_path)
    alias = tmp_path / "linked-link"
    alias.symlink_to(linked, target_is_directory=True)
    packets = _production_packets(database)

    packet = _create_at(packets, str(alias))
    expected = compute_git_worktree_identity(str(linked))
    assert packet.worktree == str(alias)
    assert packet.worktree_identity == expected
    assert expected.startswith("wt:phys:")
    assert (
        database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()[0]
        == expected
    )
    # Correction 3f756037 (Sol packet 2, important): ``checkout_key`` is
    # the canonical realpath -- resolved through the ALIAS to the SAME
    # target ``linked`` names -- persisted at this SAME write boundary.
    assert (
        database.execute(
            "SELECT checkout_key FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()[0]
        == os.path.realpath(str(linked))
    )

    alias.unlink()
    assert packets.get(packet.packet_id).worktree_identity == expected
    assert packets.for_issue("INFRA-186")[0].worktree_identity == expected


def test_create_never_refuses_an_existing_non_git_worktree(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-371 correction 18656c91 (P0): a ``worktree`` that is a
    plain, EXISTING, non-git directory when the packet is planned is
    never refused. It gets the ONE minted ``wt:phys:<uuid>`` identity
    instead, read or minted into its own ``.hermes-worktree-identity``
    marker; the packet row is written exactly as for a real checkout.
    (See ``test_create_refuses_a_not_yet_existing_worktree_with_zero_
    writes`` below for the not-yet-existing case, which now refuses.)"""

    plain = tmp_path / "plain"
    plain.mkdir()
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_worktree_identity,
    )

    expected = compute_worktree_identity(str(plain))
    packet = _create_at(packets, str(plain))
    assert packet.worktree_identity == expected
    assert (
        database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()[0]
        == expected
    )
    assert (plain / ".hermes-worktree-identity").exists()


def test_create_refuses_a_not_yet_existing_worktree_with_zero_writes(
    database: Database, tmp_path: Path
) -> None:
    """Required test 1: a packet planned against a ``worktree`` that
    does not exist AT ALL yet is refused typed
    (``worktree_identity_unprovable``), with ZERO rows or events
    written -- never a second, comparable identity (the removed
    ancestor-resolution ``wt:path:`` fallback). After the checkout is
    materialized (``git worktree add``), the SAME path plans
    successfully and gets one identical identity to a lease registered
    against the same checkout."""

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(("git", "init", "-q", str(repo)), check=True)
    subprocess.run(
        ("git", "config", "user.email", "a@b.c"), cwd=repo, check=True
    )
    subprocess.run(("git", "config", "user.name", "a"), cwd=repo, check=True)
    (repo / "f.txt").write_text("x")
    subprocess.run(("git", "add", "."), cwd=repo, check=True)
    subprocess.run(
        ("git", "commit", "-q", "-m", "seed"), cwd=repo, check=True, capture_output=True
    )
    future = tmp_path / "future-lane"

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_worktree_identity,
    )

    with pytest.raises(PacketRefused, match="worktree_identity_unprovable") as excinfo:
        _create_at(packets, str(future))
    # Finding 6 (pre-submission critique, correction 18656c91): a stable
    # ``code`` attribute, never string-matched from the message.
    assert excinfo.value.code == "worktree_identity_unprovable"

    assert database.execute("SELECT COUNT(*) FROM subagent_packets").fetchone()[0] == 0
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_type = 'subagent_packet'"
        ).fetchone()[0]
        == 0
    )

    subprocess.run(
        ("git", "worktree", "add", "-q", str(future), "-b", "feature/future-lane"),
        cwd=repo,
        check=True,
        capture_output=True,
    )
    expected = compute_git_worktree_identity(str(future))
    packet = _create_at(packets, str(future))
    assert packet.worktree_identity == expected


def test_create_refuses_a_tracked_root_marker_with_zero_writes(
    database: Database, tmp_path: Path
) -> None:
    """Correction 97071647 (Sol packet 1), corrected by correction
    1b5bd510 (Sol packet 1, critical): a plain-directory root identity
    marker that git's index already names -- swept in by the SAME
    ``git add -A`` that turns the directory into a repository, before
    this store ever gets a chance to migrate and exclude it -- cannot
    prove its provenance (a clone would carry the identical committed
    file), so ``create`` refuses typed with ZERO rows or events
    written, exactly like the not-yet-existing-worktree refusal above
    -- never a silent reuse, and never a second identity minted either.
    Untracking the marker (``git rm --cached``) is NECESSARY but not
    sufficient once it was ever committed (Sol's packet 1 finding): the
    copied bytes remain in the working tree, so ``create`` refuses
    AGAIN for historical provenance, and only deleting the marker file
    itself recovers -- with a FRESH identity, never the checkout's
    original one."""

    tracked = tmp_path / "tracked"
    tracked.mkdir()
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_worktree_identity,
    )

    # Mint the plain-directory marker, then sweep it into the very
    # first commit before ever recomputing the identity.
    plain_identity = compute_worktree_identity(str(tracked))
    subprocess.run(("git", "init", "-q", str(tracked)), check=True)
    subprocess.run(("git", "config", "user.email", "a@b.c"), cwd=tracked, check=True)
    subprocess.run(("git", "config", "user.name", "a"), cwd=tracked, check=True)
    subprocess.run(("git", "add", "-A"), cwd=tracked, check=True)
    subprocess.run(
        ("git", "commit", "-q", "-m", "seed"),
        cwd=tracked,
        check=True,
        capture_output=True,
    )

    with pytest.raises(PacketRefused, match="worktree_identity_unprovable") as excinfo:
        _create_at(packets, str(tracked))
    assert excinfo.value.code == "worktree_identity_unprovable"

    assert database.execute("SELECT COUNT(*) FROM subagent_packets").fetchone()[0] == 0
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_type = 'subagent_packet'"
        ).fetchone()[0]
        == 0
    )
    assert not (tracked / ".git" / "hermes-worktree-identity").exists()

    subprocess.run(
        ("git", "rm", "--cached", ".hermes-worktree-identity"),
        cwd=tracked,
        check=True,
        capture_output=True,
    )
    # Untracking alone is not enough: the marker was committed, so this
    # refuses AGAIN, now for historical provenance -- zero writes still.
    with pytest.raises(PacketRefused, match="worktree_identity_unprovable") as excinfo2:
        _create_at(packets, str(tracked))
    assert excinfo2.value.code == "worktree_identity_unprovable"
    assert "committed at some point" in str(excinfo2.value)
    assert database.execute("SELECT COUNT(*) FROM subagent_packets").fetchone()[0] == 0
    assert (tracked / ".hermes-worktree-identity").exists()

    # Deleting the marker file itself is the further recovery: a FRESH
    # identity is minted, never the checkout's original one.
    (tracked / ".hermes-worktree-identity").unlink()
    packet = _create_at(packets, str(tracked))
    assert packet.worktree_identity != plain_identity


# --- INFRA-371 correction 34c0d70b (Sol packet 1, critical): ONE resolved -----
# checkout per write, revalidated at the INSERT boundary. ------------------------


def _retarget_symlink(alias: Path, target: Path) -> None:
    alias.unlink()
    alias.symlink_to(target, target_is_directory=True)


def _zero_packet_writes(database: Database) -> None:
    assert database.scalar("SELECT COUNT(*) FROM subagent_packets") == 0
    assert database.scalar("SELECT COUNT(*) FROM events") == 0
    assert database.scalar("SELECT COUNT(*) FROM work_edges") == 0
    assert database.scalar("SELECT COUNT(*) FROM worktree_identity_reseeds") == 0


def test_create_symlink_retarget_after_resolution_refuses_checkout_moved_then_retry_is_coherent(  # noqa: E501
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol correction 34c0d70b (packet 1, critical), required test 1, the
    ``SubagentPackets.create`` write boundary. Sol's reproduction:
    ``checkout_key`` was persisted from one ``os.path.realpath`` and
    ``worktree_identity`` derived through a SECOND observation, so a
    symlink retarget between them committed checkout A's key beside
    checkout B's identity. Both now come from ONE resolution
    (``resolve_checkout_for_write``), and the retarget window that
    remains -- after resolution, before the INSERT -- is closed by
    ``revalidate_resolved_checkout`` inside the same transaction: the
    write is refused typed (``checkout_moved``) with ZERO rows, events,
    edges or reseed-projection rows, never a split pair. A retry, with
    the alias now stably naming B, commits ONE coherent pair for B."""

    repo, linked = _git_repo_with_worktree(tmp_path)
    checkout_a, checkout_b = repo, linked
    alias = tmp_path / "alias"
    alias.symlink_to(checkout_a, target_is_directory=True)
    packets = _production_packets(database)

    original = subagent_packets_module.resolve_checkout_for_write
    retarget = {"armed": True}

    def resolve_then_retarget(connection, path, compute, **kwargs):
        resolved = original(connection, path, compute, **kwargs)
        if retarget["armed"]:
            retarget["armed"] = False
            # The prior code's two observation points straddled exactly
            # this moment: key already taken from A, identity not yet.
            _retarget_symlink(alias, checkout_b)
        return resolved

    monkeypatch.setattr(
        subagent_packets_module, "resolve_checkout_for_write", resolve_then_retarget
    )
    with pytest.raises(PacketRefused, match="checkout_moved") as excinfo:
        _create_at(packets, str(alias))
    assert excinfo.value.code == "checkout_moved"
    assert isinstance(excinfo.value, subagent_packets_module.PacketCheckoutMoved)
    _zero_packet_writes(database)
    assert os.path.realpath(str(alias)) == os.path.realpath(str(checkout_b))

    # The retry resolves the alias afresh -- it now names B -- and commits
    # exactly one coherent (checkout_key, worktree_identity) pair FOR B.
    packet = _create_at(packets, str(alias))
    row = database.execute(
        "SELECT worktree, worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        (packet.packet_id,),
    ).fetchone()
    identity_a = compute_git_worktree_identity(str(checkout_a))
    identity_b = compute_git_worktree_identity(str(checkout_b))
    assert identity_a != identity_b
    assert row["worktree"] == str(alias)
    assert row["worktree_identity"] == identity_b
    assert row["checkout_key"] == os.path.realpath(str(checkout_b))
    assert database.scalar("SELECT COUNT(*) FROM subagent_packets") == 1


def test_create_rename_swap_after_resolution_refuses_checkout_moved_then_retry_is_coherent(  # noqa: E501
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The realpath TEXT can stay identical while the directory behind
    it is swapped (``mv A A.old && mv B A``): no symlink is involved, so
    only the captured device/inode proves the change. Same typed
    zero-write refusal at the INSERT boundary; the retry commits one
    coherent pair for the directory now at the path."""

    # Two plain (non-git) checkouts, whose ``.hermes-worktree-identity``
    # markers travel with the directory on rename -- the production
    # ``compute_worktree_identity`` seam, since a primary git checkout
    # cannot be swapped out from under its own linked worktrees.
    path = tmp_path / "swap-lane"
    path.mkdir()
    other = tmp_path / "swap-other"
    other.mkdir()
    identity_a = compute_worktree_identity(str(path))
    identity_b = compute_worktree_identity(str(other))
    assert identity_a != identity_b
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_worktree_identity,
    )

    original = subagent_packets_module.resolve_checkout_for_write
    swap = {"armed": True}

    def resolve_then_swap(connection, requested, compute, **kwargs):
        resolved = original(connection, requested, compute, **kwargs)
        if swap["armed"]:
            swap["armed"] = False
            os.rename(path, tmp_path / "swap-lane.old")
            os.rename(other, path)
        return resolved

    monkeypatch.setattr(
        subagent_packets_module, "resolve_checkout_for_write", resolve_then_swap
    )
    with pytest.raises(PacketRefused, match="checkout_moved") as excinfo:
        _create_at(packets, str(path))
    assert excinfo.value.code == "checkout_moved"
    _zero_packet_writes(database)

    packet = _create_at(packets, str(path))
    row = database.execute(
        "SELECT worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        (packet.packet_id,),
    ).fetchone()
    # The directory now at ``path`` is the former ``other``: its marker
    # moved with it, so the committed pair is B's identity beside B's
    # (new) realpath -- never A's identity or A's stale inode.
    assert row["worktree_identity"] == identity_b
    assert row["checkout_key"] == os.path.realpath(str(path))


# -- INFRA-585 correction 9c01fce3 packet 4: a pre-minted scratch checkout --


def _create_planned_at(
    packets: SubagentPackets, worktree: str, *, premint: str | None = "demo"
) -> SubagentPacket:
    return packets.create(
        issue_id="INFRA-186",
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION_A,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree=worktree,
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
        premint_repository_identity=premint,
    )


def _real_identity_packets(database: Database) -> SubagentPackets:
    return SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_worktree_identity,
        changed_paths=lambda worktree: frozenset(),
    )


def test_the_preminted_identity_equals_compute_worktree_identity_once_created(
    database: Database, tmp_path: Path
) -> None:
    """The packet is planned before its checkout exists, with the pure
    pre-minted identity; the reservation creates the checkout (here
    ``git worktree add``) and proves ``compute_worktree_identity`` on it
    returns exactly that identity, journaling the seeded marker once."""

    from hermes_orchestrator.graph_lifecycle import premint_worktree_identity

    repo, _linked = _git_repo_with_worktree(tmp_path)
    future = tmp_path / "scratch" / "ENG-9-rework-abcdef01"
    packets = _real_identity_packets(database)

    packet = _create_planned_at(packets, str(future))

    assert not future.exists()
    expected = premint_worktree_identity("demo", str(future))
    assert packet.worktree_identity == expected
    assert (
        database.scalar(
            "SELECT checkout_key FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        )
        == os.path.realpath(future)
    )

    created: list[str] = []

    def provision(planned: SubagentPacket) -> bool:
        created.append(planned.packet_id)
        subprocess.run(
            ("git", "worktree", "add", "-q", str(future), "-b", "rework"),
            cwd=repo,
            check=True,
            capture_output=True,
        )
        return True

    packets.checkout_provisioner = provision
    reserved = packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )

    assert created == [packet.packet_id]
    assert reserved.state == "reserved"
    assert compute_worktree_identity(str(future)) == expected
    assert compute_git_worktree_identity(str(future)) == expected
    assert events_of(database, "subagent_packet.identity_reseeded") == [
        packet.packet_id
    ]


def test_a_missing_path_without_a_premint_is_still_refused(
    database: Database, tmp_path: Path
) -> None:
    from hermes_orchestrator.subagent_packets import PacketWorktreeIdentityUnprovable

    packets = _real_identity_packets(database)

    with pytest.raises(PacketWorktreeIdentityUnprovable):
        _create_planned_at(packets, str(tmp_path / "missing"), premint=None)
    assert database.scalar("SELECT COUNT(*) FROM subagent_packets") == 0


def test_a_provisioned_checkout_with_another_identity_refuses_with_zero_writes(
    database: Database, tmp_path: Path
) -> None:
    """The checkout at the path already carries a different marker than
    the packet was planned with: the reservation refuses typed
    (``checkout_identity_mismatch``) and writes nothing; the packet stays
    planned."""

    from hermes_orchestrator.subagent_packets import (
        CHECKOUT_IDENTITY_MISMATCH,
        PacketCheckoutIdentityMismatch,
    )

    future = tmp_path / "scratch" / "ENG-9-rework-abcdef01"
    packets = _real_identity_packets(database)
    packet = _create_planned_at(packets, str(future))

    def provision(_planned: SubagentPacket) -> bool:
        future.mkdir(parents=True)
        (future / ".hermes-worktree-identity").write_text(
            "00000000-0000-4000-8000-000000000000\n", encoding="utf-8"
        )
        return True

    packets.checkout_provisioner = provision
    before = row_snapshot(database, packet.packet_id)
    events = all_event_rows(database)

    with pytest.raises(PacketCheckoutIdentityMismatch) as refused:
        packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    assert refused.value.code == CHECKOUT_IDENTITY_MISMATCH
    assert row_snapshot(database, packet.packet_id) == before
    assert all_event_rows(database) == events
    assert packets.get(packet.packet_id).state == "planned"


def test_a_provisioner_that_does_not_own_the_packet_leaves_reservation_unchanged(
    packets: SubagentPackets,
) -> None:
    packet = create(packets)
    seen: list[str] = []

    def provision(planned: SubagentPacket) -> bool:
        seen.append(planned.packet_id)
        return False

    packets.checkout_provisioner = provision
    reserved = packets.reserve(
        packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
    )

    assert seen == [packet.packet_id]
    assert reserved.state == "reserved"
    # An already-reserved packet is never provisioned again.
    with pytest.raises(PacketRefused):
        packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_B)
    assert seen == [packet.packet_id]
