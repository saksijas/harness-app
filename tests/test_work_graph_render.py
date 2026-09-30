"""Tests for the work-graph visual rendering adapter (INFRA-258, slice 1).

Seeding reuses the exact helpers ``tests/test_project_work_graph.py``
already established (``seed_issue``/``seed_packet``/``WorkGraphStore``) so
the graphs exercised here are built the same way the real system builds
them, never a hand-rolled shortcut.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.execution_occupancy import resolve_slot_limit
from hermes_orchestrator.project_work_graph import (
    WorkGraph,
    WorkGraphStore,
    build_graph,
    issue_node_id,
    packet_node_id,
    roadmap_node_id,
)
from hermes_orchestrator.work_graph_render import (
    _ROLE_CLASS_DEFS,
    _STATE_CLASS_DEFS,
    _STATE_TO_CLASS,
    MermaidDocument,
    MmdfluxError,
    MmdfluxRenderer,
    MmdsDocument,
    NodeGeometry,
    _role_class,
    emit_mermaid,
    inspect_node,
    render_work_graph,
)

PROJECT = "demo"
NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=UTC)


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
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO subagent_packets("
            "packet_id, issue_id, project_key, cell_id, session_id, "
            "generation, model_tier, effort, allowed_files_json, "
            "worktree, depends_on_json, red_test, verification_json, "
            "invariants, resource_note, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, 'medium', ?, ?, ?, 'test_x', "
            "'[]', 'inv', 'note', ?, ?, ?)",
            (
                packet_id,
                issue_id,
                project_key,
                cell_id,
                session_id,
                model_tier,
                json.dumps(allowed_files or ["src/a.py"]),
                worktree or f"/tmp/lane-{packet_id}",
                json.dumps(depends_on or []),
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _seed_representative_graph(database: Database) -> WorkGraph:
    """One issue running behind a reserved packet, a ready packet on the
    same issue, a done issue, one obsolete (now cancelled) packet on that
    done issue, and a blocked roadmap node gated behind the running
    issue -- every node kind, every rendered state bucket (running, ready,
    blocked, and both settled states done/cancelled), and both a lead and
    an implementer-child owner role, in one graph with one real edge."""

    seed_issue(database, "INFRA-1", state="in_development")
    seed_packet(
        database,
        "packet-reserved-1",
        issue_id="INFRA-1",
        state="reserved",
        allowed_files=["src/a.py"],
    )
    seed_packet(
        database,
        "packet-ready-1",
        issue_id="INFRA-1",
        state="planned",
        allowed_files=["src/b.py"],
    )
    seed_issue(database, "INFRA-2", state="done")
    seed_packet(
        database,
        "packet-obsolete-1",
        issue_id="INFRA-2",
        state="planned",
        allowed_files=["src/c.py"],
    )

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    roadmap_id = roadmap_node_id("phase-2")
    store.upsert_node(node_id=roadmap_id, project_key=PROJECT, title="Phase 2")
    store.upsert_edge(
        from_node=issue_node_id("INFRA-1"),
        to_node=roadmap_id,
        project_key=PROJECT,
    )
    store.set_state(roadmap_id, "blocked", reason="waiting on legal review")

    return build_graph(database, PROJECT, now=NOW, slot_limit=resolve_slot_limit())


class TestEmitMermaid:
    def test_mermaid_emission_is_deterministic_and_names_every_node_edge_state_and_role(
        self, database: Database
    ) -> None:
        graph = _seed_representative_graph(database)

        first = emit_mermaid(graph)
        second = emit_mermaid(graph)

        assert isinstance(first, MermaidDocument)
        assert first.text == second.text
        assert first.id_map == second.id_map

        # Every node id is in the map, and its mapped id is used in the
        # text.
        assert set(first.id_map) == {node.node_id for node in graph.nodes}
        for node_id, mermaid_id in first.id_map.items():
            assert mermaid_id in first.text, node_id

        # The one real edge (issue:INFRA-1 -> roadmap:phase-2) appears.
        from_id = first.id_map[issue_node_id("INFRA-1")]
        to_id = first.id_map[roadmap_node_id("phase-2")]
        assert len(graph.edges) == 1
        assert f"{from_id} --> {to_id}" in first.text

        # Every state bucket present in the seeded graph has its classDef
        # and is applied to at least one node.
        states = {node.state for node in graph.nodes}
        assert states == {"running", "ready", "blocked", "done", "cancelled"}
        assert "classDef state_running" in first.text
        assert "classDef state_ready" in first.text
        assert "classDef state_blocked" in first.text
        assert "classDef state_settled" in first.text

        # Each node gets its state and role applied via two separate
        # ``class`` statements (state first, then role) -- mmdflux 2.6.1
        # silently drops the ``mmdflux-node-style-v1`` extension for a
        # comma-joined ``class <id> a,b`` assignment (verified empirically
        # against the installed binary), but preserves and merges two
        # separate ``class <id> a`` / ``class <id> b`` statements for the
        # same node id, with the later statement's classDef properties
        # winning on conflict.
        for node in graph.nodes:
            mermaid_id = first.id_map[node.node_id]
            expected_class = {
                "running": "state_running",
                "ready": "state_ready",
                "blocked": "state_blocked",
                "done": "state_settled",
                "cancelled": "state_settled",
            }[node.state]
            assert f"class {mermaid_id} {expected_class}\n" in first.text
            assert f"class {mermaid_id} {expected_class}," not in first.text

        # Both owner-role buckets present (lead on the issues, implementer
        # child on the reserved packet) are named.
        assert "classDef role_lead" in first.text
        assert "classDef role_implementer_child" in first.text
        assert "classDef role_none" in first.text
        reserved_id = first.id_map[packet_node_id("packet-reserved-1")]
        assert f"class {reserved_id} state_running\n" in first.text
        assert f"class {reserved_id} role_implementer_child\n" in first.text
        assert f"class {reserved_id} state_running,role_implementer_child" not in (
            first.text
        )
        issue_id = first.id_map[issue_node_id("INFRA-1")]
        assert f"class {issue_id} state_running\n" in first.text
        assert f"class {issue_id} role_lead\n" in first.text
        assert f"class {issue_id} state_running,role_lead" not in first.text

        # The exact state string always survives in the node's label, even
        # for the collapsed "settled" style class.
        done_id = first.id_map[issue_node_id("INFRA-2")]
        cancelled_id = first.id_map[packet_node_id("packet-obsolete-1")]
        assert "[done]" in first.text
        assert "[cancelled]" in first.text
        assert done_id and cancelled_id  # both nodes were actually emitted

    def test_restart_consistency_across_independently_rebuilt_graphs(
        self, database: Database
    ) -> None:
        _seed_representative_graph(database)
        slot_limit = resolve_slot_limit()
        graph_a = build_graph(database, PROJECT, now=NOW, slot_limit=slot_limit)
        graph_b = build_graph(database, PROJECT, now=NOW, slot_limit=slot_limit)

        doc_a = emit_mermaid(graph_a)
        doc_b = emit_mermaid(graph_b)

        assert doc_a.text == doc_b.text
        assert doc_a.id_map == doc_b.id_map


class TestMmdsParsing:
    def test_mmds_document_maps_geometry_and_waypoints_back_to_node_ids(self) -> None:
        # A fixture captured from the real ``mmdflux --format mmds`` binary
        # (mmdflux 2.6.1) on a three-node chain
        # ``issue_INFRA_1 --> packet_pkt_1``, ``issue_INFRA_1 -->
        # roadmap_phase_2``, ``packet_pkt_1 --> roadmap_phase_2`` -- ids
        # renamed here to work-graph-shaped Mermaid ids, geometry left
        # exactly as captured. The ``org.mmdflux.node-style.v1`` entries
        # (``classNames``/``color``/``fill``/``stroke``/``stroke-width``)
        # are the real shape the binary emits for two separate ``class
        # <id> <state>`` / ``class <id> <role>`` statements on one node --
        # see ``TestMmdfluxRendererRealBinary`` below for the live-binary
        # assertion this is a frozen snapshot of.
        raw = {
            "version": 1,
            "profiles": [
                "mmds-core-v1",
                "mmdflux-text-v1",
                "mmdflux-node-style-v1",
                "mmdflux-text-metrics-v1",
            ],
            "extensions": {
                "org.mmdflux.node-style.v1": {
                    "nodes": {
                        "issue_INFRA_1": {
                            "classNames": ["state_running", "role_lead"],
                            "color": "#0b3d91",
                            "fill": "#d0ebff",
                            "stroke": "#5f3dc4",
                            "stroke-width": "3px",
                        },
                        "roadmap_phase_2": {
                            "classNames": ["state_blocked", "role_none"],
                            "color": "#7d1a1a",
                            "fill": "#ffe3e3",
                            "stroke": "#495057",
                            "stroke-width": "1px",
                        },
                    }
                },
                "org.mmdflux.render.text.v1": {
                    "projection": {
                        "edge_waypoints": {
                            "1": [{"rank": 1, "x": 171.3671875, "y": 97.0}]
                        },
                        "label_positions": {},
                        "node_ranks": {
                            "issue_INFRA_1": 0,
                            "packet_pkt_1": 1,
                            "roadmap_phase_2": 2,
                        },
                    }
                },
            },
            "defaults": {
                "node": {"shape": "rectangle"},
                "edge": {
                    "stroke": "solid",
                    "arrow_start": "none",
                    "arrow_end": "normal",
                    "minlen": 1,
                },
            },
            "geometry_level": "layout",
            "metadata": {
                "diagram_type": "flowchart",
                "direction": "LR",
                "bounds": {"width": 292.734375, "height": 70.0},
                "engine": "flux-layered",
            },
            "nodes": [
                {
                    "id": "issue_INFRA_1",
                    "label": "issue: INFRA-1 [running]",
                    "position": {"x": 64.68359375, "y": 35.0},
                    "size": {"width": 113.3671875, "height": 54.0},
                },
                {
                    "id": "packet_pkt_1",
                    "label": "packet: pkt-1 [ready]",
                    "position": {"x": 228.05078125, "y": 35.0},
                    "size": {"width": 113.3671875, "height": 54.0},
                },
                {
                    "id": "roadmap_phase_2",
                    "label": "roadmap: phase-2 [blocked]",
                    "position": {"x": 391.41796875, "y": 35.0},
                    "size": {"width": 113.3671875, "height": 54.0},
                },
            ],
            "edges": [
                {"id": "e0", "source": "issue_INFRA_1", "target": "packet_pkt_1"},
                {"id": "e1", "source": "issue_INFRA_1", "target": "roadmap_phase_2"},
                {"id": "e2", "source": "packet_pkt_1", "target": "roadmap_phase_2"},
            ],
        }
        id_map = {
            issue_node_id("INFRA-1"): "issue_INFRA_1",
            packet_node_id("pkt-1"): "packet_pkt_1",
            roadmap_node_id("phase-2"): "roadmap_phase_2",
        }

        document = MmdsDocument.from_raw(raw, id_map)

        geometry_by_id = document.node_geometry
        assert geometry_by_id[issue_node_id("INFRA-1")] == NodeGeometry(
            node_id=issue_node_id("INFRA-1"),
            x=64.68359375,
            y=35.0,
            width=113.3671875,
            height=54.0,
            rank=0,
        )
        assert geometry_by_id[roadmap_node_id("phase-2")].rank == 2

        waypointed = next(
            edge
            for edge in document.edges
            if edge.from_node == issue_node_id("INFRA-1")
            and edge.to_node == roadmap_node_id("phase-2")
        )
        assert waypointed.waypoints == ((171.3671875, 97.0),)

        straight = next(
            edge
            for edge in document.edges
            if edge.from_node == issue_node_id("INFRA-1")
            and edge.to_node == packet_node_id("pkt-1")
        )
        assert straight.waypoints == ()

        styles_by_id = {style.node_id: style for style in document.node_styles}
        assert styles_by_id[issue_node_id("INFRA-1")].class_names == (
            "state_running",
            "role_lead",
        )
        assert styles_by_id[issue_node_id("INFRA-1")].fill == "#d0ebff"

    def test_mmds_document_tolerates_absent_extensions(self) -> None:
        raw = {
            "version": 1,
            "profiles": ["mmds-core-v1"],
            "extensions": {},
            "nodes": [
                {
                    "id": "a",
                    "label": "A",
                    "position": {"x": 0.0, "y": 0.0},
                    "size": {"width": 10.0, "height": 10.0},
                }
            ],
            "edges": [],
        }

        document = MmdsDocument.from_raw(raw, {"issue:A": "a"})

        assert document.nodes == (
            NodeGeometry(
                node_id="issue:A", x=0.0, y=0.0, width=10.0, height=10.0, rank=None
            ),
        )
        assert document.edges == ()
        assert document.node_styles == ()


class TestMmdfluxRendererUnavailable:
    def test_unavailable_binary_yields_reason_no_exception_and_still_emits_mermaid(
        self, database: Database
    ) -> None:
        graph = _seed_representative_graph(database)
        renderer = MmdfluxRenderer("/no/such/binary/mmdflux-does-not-exist")

        assert renderer.available() is False

        rendered = render_work_graph(graph, renderer)

        assert rendered.unavailable_reason is not None
        assert "mmdflux" in rendered.unavailable_reason
        assert rendered.text is None
        assert rendered.svg is None
        assert rendered.geometry is None
        assert rendered.mermaid  # mermaid text still emitted
        assert set(rendered.id_map) == {node.node_id for node in graph.nodes}

    def test_render_text_raises_typed_error_when_binary_missing(self) -> None:
        renderer = MmdfluxRenderer("/no/such/binary/mmdflux-does-not-exist")
        with pytest.raises(MmdfluxError):
            renderer.render_text("flowchart LR\n  a[\"A\"]\n")


@pytest.mark.skipif(
    shutil.which("mmdflux") is None, reason="mmdflux binary not installed"
)
class TestMmdfluxRendererRealBinary:
    def test_real_binary_renders_text_svg_and_mmds_for_every_node(
        self, database: Database
    ) -> None:
        graph = _seed_representative_graph(database)
        renderer = MmdfluxRenderer("mmdflux")
        assert renderer.available() is True

        rendered = render_work_graph(graph, renderer)

        assert rendered.unavailable_reason is None
        assert rendered.text
        assert rendered.svg is not None and "<svg" in rendered.svg
        assert rendered.geometry is not None

        geometry_ids = set(rendered.geometry.node_geometry)
        assert geometry_ids == {node.node_id for node in graph.nodes}
        for node in graph.nodes:
            geometry = rendered.geometry.node_geometry[node.node_id]
            assert geometry.width > 0
            assert geometry.height > 0

    def test_real_binary_svg_and_mmds_carry_state_fill_and_role_stroke_per_node(
        self, database: Database
    ) -> None:
        """A ready/running/blocked/settled node each get a non-default SVG
        fill matching their rendered state and a non-default stroke/
        stroke-width matching their owner role, and the MMDS node-style
        extension names both classes for each -- proving the fix for the
        original defect (a comma-joined ``class <id> a,b`` assignment that
        mmdflux 2.6.1 silently drops, leaving every node with the library's
        plain default style: ``fill="white" stroke="#333"
        stroke-width="1.00"``)."""

        graph = _seed_representative_graph(database)
        document = emit_mermaid(graph)
        renderer = MmdfluxRenderer("mmdflux")
        assert renderer.available() is True

        svg = renderer.render_svg(document.text)
        mmds = renderer.render_mmds(document)

        nodes_by_id = {node.node_id: node for node in graph.nodes}
        styles_by_id = {style.node_id: style for style in mmds.node_styles}

        # One representative node per rendered state bucket -- "settled"
        # covers both "done" and "cancelled" node.state values, both
        # exercised here since the seeded graph carries one of each.
        representative_node_ids = {
            "ready": packet_node_id("packet-ready-1"),
            "running": issue_node_id("INFRA-1"),
            "blocked": roadmap_node_id("phase-2"),
            "done": issue_node_id("INFRA-2"),
            "cancelled": packet_node_id("packet-obsolete-1"),
        }

        def _classdef_property(classdef_body: str, name: str) -> str:
            for declaration in classdef_body.split(","):
                key, _, value = declaration.partition(":")
                if key == name:
                    return value
            raise AssertionError(f"{name!r} not found in {classdef_body!r}")

        def _rect_style(mermaid_id: str) -> tuple[str, str, str]:
            match = re.search(
                rf'id="{re.escape(mermaid_id)}"[^>]*>\s*'
                r'<rect[^>]*fill="([^"]+)"[^>]*stroke="([^"]+)"'
                r'[^>]*stroke-width="([^"]+)"',
                svg,
            )
            assert match is not None, f"no <rect> found for node {mermaid_id!r}"
            return match.group(1), match.group(2), match.group(3)

        for state, node_id in representative_node_ids.items():
            node = nodes_by_id[node_id]
            assert node.state == state
            state_class = _STATE_TO_CLASS[state]
            role_class = _role_class(node.owner_role)
            expected_fill = _classdef_property(_STATE_CLASS_DEFS[state_class], "fill")
            expected_stroke = _classdef_property(
                _ROLE_CLASS_DEFS[role_class], "stroke"
            )
            expected_stroke_width = _classdef_property(
                _ROLE_CLASS_DEFS[role_class], "stroke-width"
            )

            mermaid_id = document.id_map[node_id]
            fill, stroke, stroke_width = _rect_style(mermaid_id)

            # Non-default: mmdflux's own default node fill/stroke, which is
            # what every node rendered as before this fix.
            assert fill != "white", (state, node_id)
            assert stroke != "#333", (state, node_id)
            assert stroke_width != "1.00", (state, node_id)

            assert fill == expected_fill, (state, node_id, fill, expected_fill)
            assert stroke == expected_stroke, (
                state,
                node_id,
                stroke,
                expected_stroke,
            )
            assert stroke_width == expected_stroke_width, (
                state,
                node_id,
                stroke_width,
                expected_stroke_width,
            )

            style = styles_by_id[node_id]
            assert state_class in style.class_names, (state, node_id)
            assert role_class in style.class_names, (state, node_id)


class TestInspectNode:
    def test_inspect_node_returns_prerequisites_dependents_owner_and_evidence(
        self, database: Database
    ) -> None:
        graph = _seed_representative_graph(database)

        issue_inspection = inspect_node(graph, issue_node_id("INFRA-1"))
        assert issue_inspection.kind == "issue"
        assert issue_inspection.state == "running"
        assert issue_inspection.owner_role == "lead"
        assert issue_inspection.dependencies == ()
        assert issue_inspection.dependents == (roadmap_node_id("phase-2"),)

        roadmap_inspection = inspect_node(graph, roadmap_node_id("phase-2"))
        assert roadmap_inspection.kind == "roadmap"
        assert roadmap_inspection.state == "blocked"
        assert roadmap_inspection.dependencies == (issue_node_id("INFRA-1"),)
        assert roadmap_inspection.dependents == ()
        assert roadmap_inspection.parked_reason == "blocked: waiting on legal review"

        reserved_inspection = inspect_node(
            graph, packet_node_id("packet-reserved-1")
        )
        assert reserved_inspection.owner_role == "implementer-child:sonnet"
        assert reserved_inspection.owner_session == "session-1"
        assert reserved_inspection.dispatch_eligible is False
        # INFRA-349 (vertical A): no ``kind='parent'`` edge was seeded for
        # this fixture, so the packet's own parent inspection field stays
        # unset -- never inferred from ``issue_id`` alone.
        assert reserved_inspection.parent_node_id is None

    def test_inspect_node_surfaces_a_packets_parent_node_id(
        self, database: Database
    ) -> None:
        """INFRA-349 (vertical A): a packet's graph-visible parent -- a
        ``kind='parent'`` ``work_edges`` row -- surfaces on its
        ``NodeInspection`` too, disjoint from ``dependencies``/
        ``dependents`` (which stay ``kind='prerequisite'`` only)."""

        _seed_representative_graph(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (
                    packet_node_id("packet-reserved-1"),
                    issue_node_id("INFRA-1"),
                    PROJECT,
                    NOW.isoformat(),
                ),
            )
        graph = build_graph(database, PROJECT, now=NOW, slot_limit=resolve_slot_limit())

        inspection = inspect_node(graph, packet_node_id("packet-reserved-1"))
        assert inspection.parent_node_id == issue_node_id("INFRA-1")
        # The parent edge never leaks into dependencies/dependents.
        assert issue_node_id("INFRA-1") not in inspection.dependencies

    def test_inspect_node_raises_key_error_for_unknown_node(
        self, database: Database
    ) -> None:
        graph = _seed_representative_graph(database)
        with pytest.raises(KeyError):
            inspect_node(graph, "issue:does-not-exist")


class TestNoWrites:
    def test_render_work_graph_never_changes_database_row_counts(
        self, database: Database
    ) -> None:
        graph = _seed_representative_graph(database)

        def _row_counts() -> dict[str, int]:
            tables = (
                "admitted_issues",
                "subagent_packets",
                "work_nodes",
                "work_edges",
                "events",
            )
            return {
                table: database.execute(
                    f"SELECT COUNT(*) AS n FROM {table}"
                ).fetchone()["n"]
                for table in tables
            }

        before = _row_counts()
        renderer = MmdfluxRenderer("/no/such/binary/mmdflux-does-not-exist")
        render_work_graph(graph, renderer)
        emit_mermaid(graph)
        inspect_node(graph, issue_node_id("INFRA-1"))
        after = _row_counts()

        assert before == after
