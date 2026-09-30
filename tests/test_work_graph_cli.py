"""Tests for the roadmap importer and text renderer (INFRA-253)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.dashboard_sources import _work_graph_fact_or_missing
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_work_graph import WorkGraphStore, build_graph
from hermes_orchestrator.scheduler import graph_snapshot, select_dispatch
from hermes_orchestrator.work_graph_cli import (
    WorkGraphImportError,
    import_roadmap,
    inspection_as_dict,
    mmdflux_binary_from_env,
    render_inspect,
    render_show,
    renderable_graph,
    unresolved_roadmap_endpoint,
)
from hermes_orchestrator.work_graph_render import emit_mermaid, inspect_node
from tests.test_cli import base_arguments, invoke
from tests.test_project_work_graph import seed_issue, seed_packet

PROJECT = "agent-orchestration"
NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=UTC)

_PR2_PROJECT = "pr2"
_PR2_ROADMAP_FILE = (
    Path(__file__).resolve().parents[1] / "docs" / "roadmap" / "pr2.work-graph.json"
)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def event_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


def base_document() -> dict:
    return {
        "project_key": PROJECT,
        "nodes": [
            {
                "node_id": "roadmap:infra-215-wiring-candidate",
                "title": "INFRA-215: submit wiring candidate",
                "deliverable": "PR from slice/infra-215-receipt-wiring",
                "claims": ["branch:slice/infra-215-receipt-wiring"],
            },
            {
                "node_id": "roadmap:infra-215-live-adoption-canary",
                "title": "INFRA-215: live adoption canary",
            },
        ],
        "edges": [
            {
                "from": "packet:da26e16774dd4896be866ab64b9631cd",
                "to": "roadmap:infra-215-wiring-candidate",
            },
            {
                "from": "roadmap:infra-215-wiring-candidate",
                "to": "roadmap:infra-215-live-adoption-canary",
            },
        ],
    }


def test_import_is_idempotent(database: Database) -> None:
    events = EventStore(database)
    document = base_document()

    first = import_roadmap(
        database, project_key=PROJECT, document=document, events=events
    )
    assert first.nodes_upserted == (
        "roadmap:infra-215-wiring-candidate",
        "roadmap:infra-215-live-adoption-canary",
    )
    assert set(first.edges_upserted) == {
        "packet:da26e16774dd4896be866ab64b9631cd->roadmap:infra-215-wiring-candidate",
        "roadmap:infra-215-wiring-candidate->roadmap:infra-215-live-adoption-canary",
    }
    assert first.unchanged == ()
    count_after_first = event_count(database)
    assert count_after_first > 0

    second = import_roadmap(
        database, project_key=PROJECT, document=document, events=events
    )
    assert second.nodes_upserted == ()
    assert second.edges_upserted == ()
    assert set(second.unchanged) == {
        "roadmap:infra-215-live-adoption-canary",
        "roadmap:infra-215-wiring-candidate",
        "packet:da26e16774dd4896be866ab64b9631cd->roadmap:infra-215-wiring-candidate",
        "roadmap:infra-215-wiring-candidate->roadmap:infra-215-live-adoption-canary",
    }
    # No event was journaled for the unchanged second import.
    assert event_count(database) == count_after_first


def test_import_refuses_edge_naming_unknown_roadmap_node(
    database: Database,
) -> None:
    """INFRA-265: an edge whose ``roadmap:`` endpoint is neither defined
    in this document nor already durable for the project fails the
    whole import -- before a single row or event is written."""

    events = EventStore(database)
    document = {
        "project_key": PROJECT,
        "nodes": [
            {
                "node_id": "roadmap:infra-253-candidate",
                "title": "INFRA-253: submit graph/dispatch candidate",
            },
        ],
        "edges": [
            {
                "from": "roadmap:does-not-exist",
                "to": "roadmap:infra-253-candidate",
            },
        ],
    }

    with pytest.raises(WorkGraphImportError) as excinfo:
        import_roadmap(database, project_key=PROJECT, document=document, events=events)
    assert str(excinfo.value) == (
        "work-graph import: edge references unknown roadmap node "
        "'roadmap:does-not-exist'"
    )

    assert event_count(database) == 0
    assert database.scalar("SELECT count(*) FROM work_nodes") == 0
    assert database.scalar("SELECT count(*) FROM work_edges") == 0


def test_one_predicate_decides_every_roadmap_endpoint() -> None:
    """Correction 66f453ee (P2): the importer's INFRA-265 rule and the
    ``upsert-edge`` handler's new refusal are the SAME function, not two
    hand-written copies -- ``issue:``/``packet:`` exempt, ``roadmap:``
    must be known, first offender reported."""

    known = {"roadmap:known"}

    assert (
        unresolved_roadmap_endpoint(
            ("roadmap:known", "issue:INFRA-399"), known_roadmap_ids=known
        )
        is None
    )
    assert (
        unresolved_roadmap_endpoint(
            ("packet:0f3c9a", "issue:INFRA-399"), known_roadmap_ids=known
        )
        is None
    )
    assert (
        unresolved_roadmap_endpoint(
            ("roadmap:missing", "roadmap:also-missing"), known_roadmap_ids=known
        )
        == "roadmap:missing"
    )
    # A truncation that still ends on an alphanumeric -- the failure no
    # shape rule can see.
    assert (
        unresolved_roadmap_endpoint(
            ("roadmap:known", "roadmap:know"), known_roadmap_ids=known
        )
        == "roadmap:know"
    )


def test_cli_upsert_edge_refuses_an_unknown_roadmap_endpoint_like_the_importer(
    configured_repo: tuple[Path, Path],
) -> None:
    """Correction 66f453ee (P2): the ticket's existence criterion, at the
    real entry point. The importer already refused this edge (see
    :func:`test_import_refuses_edge_naming_unknown_roadmap_node`); the
    ad-hoc ``upsert-edge`` path now refuses it too, typed, exit 2, with
    zero rows and zero events -- and naming the clearing command."""

    arguments = base_arguments(configured_repo)
    state_database = Database.open(configured_repo[1] / "state.db")
    try:
        edges_before = int(state_database.scalar("SELECT count(*) FROM work_edges"))
        events_before = event_count(state_database)
    finally:
        state_database.close()

    refused = invoke(
        [
            *arguments,
            "graph",
            "upsert-edge",
            "--project",
            "demo",
            "--from",
            "roadmap:does-not-exist",
            "--to",
            "issue:INFRA-399",
        ]
    )

    assert refused.exit_code == 2, refused.output
    assert "'roadmap:does-not-exist'" in refused.stderr
    assert "is not a roadmap node of project 'demo'" in refused.stderr
    assert "work-graph upsert-node" in refused.stderr

    state_database = Database.open(configured_repo[1] / "state.db")
    try:
        assert (
            int(state_database.scalar("SELECT count(*) FROM work_edges"))
            == edges_before
        )
        assert event_count(state_database) == events_before
    finally:
        state_database.close()


def test_import_accepts_edge_once_roadmap_node_defined_in_same_document(
    database: Database,
) -> None:
    """The identical edge from the refusal test above succeeds once its
    ``roadmap:`` endpoint is itself defined by a node in the document."""

    events = EventStore(database)
    document = {
        "project_key": PROJECT,
        "nodes": [
            {
                "node_id": "roadmap:does-not-exist",
                "title": "Now it exists",
            },
            {
                "node_id": "roadmap:infra-253-candidate",
                "title": "INFRA-253: submit graph/dispatch candidate",
            },
        ],
        "edges": [
            {
                "from": "roadmap:does-not-exist",
                "to": "roadmap:infra-253-candidate",
            },
        ],
    }

    report = import_roadmap(
        database, project_key=PROJECT, document=document, events=events
    )
    assert (
        "roadmap:does-not-exist->roadmap:infra-253-candidate"
        in report.edges_upserted
    )
    assert report.unresolved == ()


def test_import_accepts_edge_when_roadmap_node_already_durable(
    database: Database,
) -> None:
    """The same edge also succeeds when its ``roadmap:`` endpoint was
    made durable by an earlier import, even though this later document
    never redefines that node."""

    events = EventStore(database)
    import_roadmap(
        database,
        project_key=PROJECT,
        document={
            "project_key": PROJECT,
            "nodes": [{"node_id": "roadmap:already-durable", "title": "Prior node"}],
            "edges": [],
        },
        events=events,
    )

    later = {
        "project_key": PROJECT,
        "nodes": [
            {
                "node_id": "roadmap:infra-253-candidate",
                "title": "INFRA-253: submit graph/dispatch candidate",
            },
        ],
        "edges": [
            {
                "from": "roadmap:already-durable",
                "to": "roadmap:infra-253-candidate",
            },
        ],
    }
    report = import_roadmap(
        database, project_key=PROJECT, document=later, events=events
    )
    assert (
        "roadmap:already-durable->roadmap:infra-253-candidate"
        in report.edges_upserted
    )


def test_import_still_accepts_edges_naming_unresolved_issue_or_packet_nodes(
    database: Database,
) -> None:
    """``issue:``/``packet:`` edge endpoints are never checked for
    existence at import time -- both are derived live and routinely
    named ahead of the row that will eventually satisfy them, so the
    refusal added for ``roadmap:`` endpoints does not apply to them."""

    events = EventStore(database)
    document = {
        "project_key": PROJECT,
        "nodes": [
            {
                "node_id": "roadmap:infra-253-candidate",
                "title": "INFRA-253: submit graph/dispatch candidate",
            },
        ],
        "edges": [
            {"from": "issue:DOES-NOT-EXIST", "to": "roadmap:infra-253-candidate"},
            {
                "from": "packet:0000000000000000000000000000dead",
                "to": "roadmap:infra-253-candidate",
            },
        ],
    }

    report = import_roadmap(
        database, project_key=PROJECT, document=document, events=events
    )
    assert set(report.edges_upserted) == {
        "issue:DOES-NOT-EXIST->roadmap:infra-253-candidate",
        "packet:0000000000000000000000000000dead->roadmap:infra-253-candidate",
    }
    edge_rows = database.execute(
        "SELECT from_node, to_node FROM work_edges WHERE project_key = ?",
        (PROJECT,),
    ).fetchall()
    stored = {(row["from_node"], row["to_node"]) for row in edge_rows}
    assert ("issue:DOES-NOT-EXIST", "roadmap:infra-253-candidate") in stored
    assert (
        "packet:0000000000000000000000000000dead",
        "roadmap:infra-253-candidate",
    ) in stored


def test_done_node_is_not_downgraded_without_force(database: Database) -> None:
    events = EventStore(database)
    document = {
        "project_key": PROJECT,
        "nodes": [
            {
                "node_id": "roadmap:infra-215-wiring-candidate",
                "title": "INFRA-215: submit wiring candidate",
                "state": "done",
            },
        ],
        "edges": [],
    }
    import_roadmap(database, project_key=PROJECT, document=document, events=events)

    replanned = {
        "project_key": PROJECT,
        "nodes": [
            {
                "node_id": "roadmap:infra-215-wiring-candidate",
                "title": "INFRA-215: submit wiring candidate",
                "state": "planned",
            },
        ],
        "edges": [],
    }

    report = import_roadmap(
        database, project_key=PROJECT, document=replanned, events=events
    )
    row = database.execute(
        "SELECT state FROM work_nodes WHERE node_id = ?",
        ("roadmap:infra-215-wiring-candidate",),
    ).fetchone()
    assert row["state"] == "done"
    assert "roadmap:infra-215-wiring-candidate" in report.unchanged

    forced = import_roadmap(
        database,
        project_key=PROJECT,
        document=replanned,
        events=events,
        force=True,
    )
    row = database.execute(
        "SELECT state FROM work_nodes WHERE node_id = ?",
        ("roadmap:infra-215-wiring-candidate",),
    ).fetchone()
    assert row["state"] == "planned"
    assert "roadmap:infra-215-wiring-candidate" in forced.nodes_upserted


def test_import_rejects_non_roadmap_node_id(database: Database) -> None:
    events = EventStore(database)
    document = {
        "project_key": PROJECT,
        "nodes": [{"node_id": "issue:INFRA-999", "title": "not a roadmap node"}],
        "edges": [],
    }
    with pytest.raises(WorkGraphImportError):
        import_roadmap(database, project_key=PROJECT, document=document, events=events)
    assert event_count(database) == 0


def test_render_show_contains_eligibility_and_wait_reason(
    database: Database,
) -> None:
    events = EventStore(database)
    document = {
        "project_key": PROJECT,
        "nodes": [
            {
                "node_id": "roadmap:optional-attribution-readout",
                "title": "Optional: read-only attribution readout by cohort",
                "optional": True,
            },
            {
                "node_id": "roadmap:slice-b-pr2-trials",
                "title": "INFRA-215 Slice B: PR2 candidate-to-merge trials",
                "state": "blocked",
                "parked_reason": "external event: PR2 lead candidate boundary",
            },
        ],
        "edges": [],
    }
    import_roadmap(database, project_key=PROJECT, document=document, events=events)

    graph = build_graph(database, PROJECT, now=NOW)
    selection = select_dispatch(graph)
    text = render_show(graph, selection)

    assert "roadmap:optional-attribution-readout" in text
    assert "not eligible" in text
    assert "not authorized (optional)" in text
    assert "external event: PR2 lead candidate boundary" in text
    assert "wait reason:" in text
    assert "dispatch selected:" in text


# ---------------------------------------------------------------------------
# INFRA-258 (slice 2): mmdflux binary resolution and the node-inspection
# renderers used by ``work-graph show --render ...`` / ``work-graph
# inspect``.
# ---------------------------------------------------------------------------


def test_mmdflux_binary_from_env_defaults_to_bare_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HERMES_MMDFLUX_BIN", raising=False)
    assert mmdflux_binary_from_env() == "mmdflux"


def test_mmdflux_binary_from_env_honors_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERMES_MMDFLUX_BIN", "/opt/tools/mmdflux")
    assert mmdflux_binary_from_env() == "/opt/tools/mmdflux"
    # Blank is treated the same as unset, never as a literal empty
    # binary name.
    monkeypatch.setenv("HERMES_MMDFLUX_BIN", "   ")
    assert mmdflux_binary_from_env() == "mmdflux"


def test_render_inspect_and_inspection_as_dict_carry_prereqs_dependents_owner(
    database: Database,
) -> None:
    events = EventStore(database)
    document = {
        "project_key": PROJECT,
        "nodes": [
            {"node_id": "roadmap:up", "title": "Upstream"},
            {"node_id": "roadmap:down", "title": "Downstream"},
        ],
        "edges": [{"from": "roadmap:up", "to": "roadmap:down"}],
    }
    import_roadmap(database, project_key=PROJECT, document=document, events=events)
    graph = build_graph(database, PROJECT, now=NOW)

    inspection = inspect_node(graph, "roadmap:down")

    text = render_inspect(inspection)
    assert "roadmap:down" in text
    assert "prerequisites: roadmap:up" in text
    assert "dependents: (none)" in text
    assert "owner: (none)/(none)" in text

    payload = inspection_as_dict(inspection)
    assert payload["node_id"] == "roadmap:down"
    assert payload["dependencies"] == ["roadmap:up"]
    assert payload["dependents"] == []
    assert payload["owner_role"] is None
    assert payload["owner_session"] is None


# ---------------------------------------------------------------------------
# INFRA-265: docs/roadmap/pr2.work-graph.json -- PR2's accepted completion
# plan as a durable work-graph DAG. Issue/packet nodes stay derived live
# from Harness state (admitted_issues/subagent_packets); only the roadmap
# nodes and edges above come from the checked-in document.
# ---------------------------------------------------------------------------


def _load_pr2_document() -> dict:
    return json.loads(_PR2_ROADMAP_FILE.read_text(encoding="utf-8"))


def test_pr2_roadmap_document_has_no_packet_refs_and_defines_every_edge_endpoint() -> (
    None
):
    """Guards future edits to the checked-in document: PR2's completion
    plan has 53 live packets already derived from Harness state, so this
    document must never hand-name one, and every ``roadmap:`` edge
    endpoint it uses must be one of its own nodes (the one ``issue:``
    edge -- OLD-2663's admitted-done handoff into the source-authority-
    repair node -- is the sole non-roadmap endpoint by design)."""

    document = _load_pr2_document()
    assert document["project_key"] == "pr2"

    node_ids = {node["node_id"] for node in document["nodes"]}
    assert node_ids, "expected at least one roadmap node"
    for node_id in node_ids:
        assert node_id.startswith("roadmap:")

    raw = json.dumps(document)
    assert "packet:" not in raw

    for edge in document["edges"]:
        for endpoint in (edge["from"], edge["to"]):
            if endpoint.startswith("roadmap:"):
                assert endpoint in node_ids, endpoint
            else:
                assert endpoint.startswith("issue:"), endpoint


def test_pr2_roadmap_import_is_restart_stable(tmp_path: Path) -> None:
    """Importing the checked-in PR2 document twice into a fresh database
    upserts nothing the second time and journals no new events; reopening
    the database (a fresh ``Database`` on the same path) yields the exact
    same roadmap node ids and edge pairs through ``build_graph``."""

    document = _load_pr2_document()
    node_ids = {node["node_id"] for node in document["nodes"]}
    edge_pairs = {(edge["from"], edge["to"]) for edge in document["edges"]}

    db_path = tmp_path / "state.db"
    database = Database.open(db_path)
    try:
        events = EventStore(database)
        first = import_roadmap(
            database, project_key=_PR2_PROJECT, document=document, events=events
        )
        assert set(first.nodes_upserted) == node_ids
        assert len(first.nodes_upserted) == len(node_ids)
        assert set(first.edges_upserted) == {f"{a}->{b}" for a, b in edge_pairs}
        assert len(first.edges_upserted) == len(edge_pairs)

        events_after_first = event_count(database)
        assert events_after_first > 0
        node_count = database.scalar(
            "SELECT count(*) FROM work_nodes WHERE project_key = ?",
            (_PR2_PROJECT,),
        )
        edge_count = database.scalar(
            "SELECT count(*) FROM work_edges WHERE project_key = ?",
            (_PR2_PROJECT,),
        )
        assert node_count == len(node_ids)
        assert edge_count == len(edge_pairs)

        second = import_roadmap(
            database, project_key=_PR2_PROJECT, document=document, events=events
        )
        assert second.nodes_upserted == ()
        assert second.edges_upserted == ()
        assert event_count(database) == events_after_first
        assert (
            database.scalar(
                "SELECT count(*) FROM work_nodes WHERE project_key = ?",
                (_PR2_PROJECT,),
            )
            == node_count
        )
        assert (
            database.scalar(
                "SELECT count(*) FROM work_edges WHERE project_key = ?",
                (_PR2_PROJECT,),
            )
            == edge_count
        )
    finally:
        database.close()

    reopened = Database.open(db_path)
    try:
        graph = build_graph(reopened, _PR2_PROJECT, now=NOW)
        roadmap_ids = {node.node_id for node in graph.nodes if node.kind == "roadmap"}
        assert roadmap_ids == node_ids
        assert {(edge.from_node, edge.to_node) for edge in graph.edges} == edge_pairs
    finally:
        reopened.close()


def test_pr2_roadmap_render_and_dashboard_snapshot_agree(
    configured_repo: tuple[Path, Path],
) -> None:
    """A production-shaped render proof: seed real admitted_issues/
    subagent_packets rows for PR2, import the checked-in roadmap through
    the CLI, then prove the ``work-graph show --render mermaid`` CLI path
    and the dashboard's Graph-panel snapshot (``scheduler.graph_snapshot``)
    both show the same nodes, routed edges, state and owner from one
    durable snapshot."""

    _repo_root, state_dir = configured_repo
    db_path = state_dir / "state.db"
    seeding = Database.open(db_path)
    try:
        seed_issue(seeding, "OLD-2663", state="done", project_key=_PR2_PROJECT)
        seed_issue(
            seeding, "OLD-3041", state="in_development", project_key=_PR2_PROJECT
        )
        seed_issue(seeding, "OLD-3139", state="done", project_key=_PR2_PROJECT)
        seed_packet(
            seeding,
            "pr2-packet-1",
            issue_id="OLD-3041",
            state="planned",
            project_key=_PR2_PROJECT,
            allowed_files=["packages/loan/src/a.ts"],
        )
        seed_packet(
            seeding,
            "pr2-packet-2",
            issue_id="OLD-3041",
            state="reserved",
            project_key=_PR2_PROJECT,
            allowed_files=["packages/loan/src/b.ts"],
        )
    finally:
        seeding.close()

    arguments = base_arguments(configured_repo)
    imported = invoke(
        [
            *arguments,
            "graph",
            "import",
            "--project",
            _PR2_PROJECT,
            "--file",
            str(_PR2_ROADMAP_FILE),
            "--json",
        ]
    )
    assert imported.exit_code == 0, imported.output
    report = json.loads(imported.stdout)
    document = _load_pr2_document()
    assert set(report["nodes_upserted"]) == {
        node["node_id"] for node in document["nodes"]
    }
    assert report["unresolved"] == []

    rendered = invoke(
        [
            *arguments,
            "graph",
            "show",
            "--project",
            _PR2_PROJECT,
            "--render",
            "mermaid",
        ]
    )
    assert rendered.exit_code == 0, rendered.output
    mermaid_text = rendered.stdout

    database = Database.open(db_path)
    try:
        graph, _selection = graph_snapshot(database, _PR2_PROJECT, now=NOW)
    finally:
        database.close()

    nodes_by_id = {node.node_id: node for node in graph.nodes}

    # Every roadmap node from the document, plus the live-derived issue
    # and packet nodes, are present in the one durable snapshot.
    for node_spec in document["nodes"]:
        assert node_spec["node_id"] in nodes_by_id
    for issue_id in ("issue:OLD-2663", "issue:OLD-3041", "issue:OLD-3139"):
        assert issue_id in nodes_by_id
    for packet_id in ("packet:pr2-packet-1", "packet:pr2-packet-2"):
        assert packet_id in nodes_by_id

    edge_pairs = {(edge["from"], edge["to"]) for edge in document["edges"]}
    assert {(edge.from_node, edge.to_node) for edge in graph.edges} >= edge_pairs

    task_1 = nodes_by_id["roadmap:pr2-task-1-recover-reconcile"]
    assert task_1.state == "done"

    task_2 = nodes_by_id["roadmap:pr2-task-2-behavioral-baseline"]
    assert task_2.parked_reason == "waiting on roadmap:pr2-source-authority-repair"

    # Owner/issue_id information from the same snapshot.
    assert (
        nodes_by_id["roadmap:pr2-source-authority-repair"].issue_id == "OLD-2663"
    )
    assert nodes_by_id["roadmap:pr2-task-4-fee-package-replay"].issue_id == "OLD-3040"
    assert nodes_by_id["roadmap:pr2-task-8-rehearsal-gates-pr"].issue_id == "OLD-3139"

    # The mermaid render (the exact code path `--render mermaid` uses)
    # reflects the very same graph: sanitized ids for every node, every
    # edge as an arrow between them, and task-1's label carrying "done".
    renderable = renderable_graph(graph)
    expected_document = emit_mermaid(renderable)
    assert mermaid_text == expected_document.text

    id_map = expected_document.id_map
    for node_id in nodes_by_id:
        assert id_map[node_id] in mermaid_text
    for from_node, to_node in edge_pairs:
        assert f"{id_map[from_node]} --> {id_map[to_node]}" in mermaid_text
    task_1_mermaid_id = id_map[task_1.node_id]
    task_1_line = next(
        line
        for line in mermaid_text.splitlines()
        if f'{task_1_mermaid_id}["' in line
    )
    assert "[done]" in task_1_line

    # The dashboard's Graph panel is built from this exact same call
    # (``_work_graph_fact_or_missing`` wraps ``graph_snapshot`` with no
    # second, independently-derived notion of the graph).
    dashboard_database = Database.open(db_path)
    try:
        fact = _work_graph_fact_or_missing(dashboard_database, _PR2_PROJECT, now=NOW)
    finally:
        dashboard_database.close()
    assert fact is not None
    assert edge_pairs <= {(f, t) for f, t, _released in fact.edges}
    task_1_edges = [edge for edge in fact.edges if edge[0] == task_1.node_id]
    assert task_1_edges and all(released for _f, _t, released in task_1_edges)


# ---------------------------------------------------------------------------
# INFRA-265 (Sol correction 28d68d79): a roadmap import validates and
# applies ONE coherent durable snapshot -- snapshot reads, endpoint
# validation, changed-row comparison, node/edge writes, and event
# journaling all inside one ``BEGIN IMMEDIATE`` transaction. These tests
# race two SEPARATE database connections (real sqlite files, real
# threads) against each other, and are driven deterministically with
# ``threading.Event``s rather than sleeps guessing at timing.
# ---------------------------------------------------------------------------

_RACE_WAIT_SECONDS = 5.0


def _open_fresh_database(db_path: Path) -> Database:
    return Database.open(db_path)


def test_race_cannot_dangle_edge_endpoint_by_rehoming_mid_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Connection 1 imports a document defining ``roadmap:x`` and the
    edge ``roadmap:x -> roadmap:y`` (``roadmap:y`` also defined in the
    document). While that import's transaction is open -- proven by
    pausing it, via a monkeypatched ``EventStore.append``, right after
    its first node write -- connection 2 concurrently tries to re-home
    ``roadmap:y`` to a different project with a plain ``upsert_node``
    call.

    Because both paths now share ``BEGIN IMMEDIATE`` writer
    serialization, connection 2 cannot make any progress (not even
    read a stale snapshot) until connection 1's transaction commits or
    rolls back. The scan at the end proves the invariant directly:
    every edge durable for project A has both endpoints still owned by
    project A -- the endpoint can never be re-homed out from under a
    committed edge.
    """

    db_path = tmp_path / "state.db"
    _open_fresh_database(db_path).close()

    project_a = "race-project-a"
    other_project = "race-project-other"

    document = {
        "project_key": project_a,
        "nodes": [
            {"node_id": "roadmap:x", "title": "X"},
            {"node_id": "roadmap:y", "title": "Y"},
        ],
        "edges": [{"from": "roadmap:x", "to": "roadmap:y"}],
    }

    node_x_written = threading.Event()
    release_import = threading.Event()
    call_count = {"n": 0}
    original_append = EventStore.append

    def pausing_append(self: EventStore, connection, event):  # type: ignore[no-untyped-def]
        result = original_append(self, connection, event)
        call_count["n"] += 1
        if call_count["n"] == 1:
            # This is connection 1's first event append (for roadmap:x),
            # still inside its open BEGIN IMMEDIATE transaction. Hold it
            # here until connection 2 has attempted -- and, being
            # blocked by the writer lock, could not possibly have
            # completed -- its rehome attempt.
            node_x_written.set()
            released = release_import.wait(timeout=_RACE_WAIT_SECONDS)
            assert released, (
                "connection 2 never signalled its rehome attempt; "
                "the race never actually happened"
            )
        return result

    monkeypatch.setattr(EventStore, "append", pausing_append)

    import_outcome: dict[str, object] = {}

    def run_import() -> None:
        connection = _open_fresh_database(db_path)
        try:
            report = import_roadmap(
                connection,
                project_key=project_a,
                document=document,
                events=EventStore(connection),
            )
            import_outcome["report"] = report
        except BaseException as error:  # pragma: no cover - failure path
            import_outcome["error"] = error
        finally:
            connection.close()

    import_thread = threading.Thread(target=run_import, name="import-a")
    import_thread.start()

    assert node_x_written.wait(timeout=_RACE_WAIT_SECONDS), (
        "import never reached its first node write"
    )

    rehome_attempted = threading.Event()
    rehome_outcome: dict[str, object] = {}

    def run_rehome() -> None:
        connection = _open_fresh_database(db_path)
        try:
            store = WorkGraphStore(connection, events=EventStore(connection))
            rehome_attempted.set()
            store.upsert_node(
                node_id="roadmap:y",
                project_key=other_project,
                title="Y (rehomed)",
            )
            rehome_outcome["ok"] = True
        except ValueError as error:
            rehome_outcome["error"] = error
        finally:
            connection.close()

    rehome_thread = threading.Thread(target=run_rehome, name="rehome-other")
    rehome_thread.start()
    assert rehome_attempted.wait(timeout=_RACE_WAIT_SECONDS), (
        "rehome thread never attempted its write"
    )

    # Connection 1 still holds the write lock (we have not released it
    # yet), so connection 2's BEGIN IMMEDIATE must still be blocked --
    # it cannot have produced any outcome yet. This is not a timing
    # guess: the lock is held until `release_import` is set below.
    for _ in range(20):
        rehome_thread.join(timeout=0.05)
        assert "ok" not in rehome_outcome and "error" not in rehome_outcome, (
            "connection 2 completed while connection 1's transaction "
            "was still open -- the writer lock did not serialize them"
        )
        if not rehome_thread.is_alive():  # pragma: no cover - defensive
            break

    release_import.set()
    import_thread.join(timeout=_RACE_WAIT_SECONDS)
    rehome_thread.join(timeout=_RACE_WAIT_SECONDS)
    assert not import_thread.is_alive(), "import thread never finished"
    assert not rehome_thread.is_alive(), "rehome thread never finished"

    assert "error" not in import_outcome, import_outcome.get("error")
    report = import_outcome["report"]
    assert set(report.nodes_upserted) == {"roadmap:x", "roadmap:y"}
    assert set(report.edges_upserted) == {"roadmap:x->roadmap:y"}

    # The rehome was refused -- never silently applied, never left the
    # import's edge dangling.
    assert "error" in rehome_outcome, rehome_outcome.get("ok")
    assert str(rehome_outcome["error"]) == (
        "work_graph store: roadmap node 'roadmap:y' belongs to project "
        f"{project_a!r}; refusing to move it to {other_project!r}"
    )

    verify = _open_fresh_database(db_path)
    try:
        edge_rows = verify.execute(
            "SELECT e.from_node, e.to_node, n_to.project_key AS to_project, "
            "n_from.project_key AS from_project "
            "FROM work_edges e "
            "JOIN work_nodes n_to ON n_to.node_id = e.to_node "
            "JOIN work_nodes n_from ON n_from.node_id = e.from_node "
            "WHERE e.project_key = ?",
            (project_a,),
        ).fetchall()
        assert edge_rows, "expected the imported edge to be durable"
        for row in edge_rows:
            # Never dangling: both endpoints of every project-A edge
            # still belong to project A.
            assert row["to_project"] == project_a
            assert row["from_project"] == project_a
        assert (
            verify.scalar(
                "SELECT project_key FROM work_nodes WHERE node_id = 'roadmap:y'"
            )
            == project_a
        )
    finally:
        verify.close()


def test_race_identical_overlapping_imports_stay_idempotent(
    tmp_path: Path,
) -> None:
    """Two threads import the IDENTICAL checked-in PR2 document through
    two separate ``Database`` handles at the same time. Durable node/
    edge counts and node/edge upsert event counts stay exactly what a
    single import would produce, and exactly one of the two reports did
    the work while the other found everything unchanged."""

    document = _load_pr2_document()
    node_ids = {node["node_id"] for node in document["nodes"]}
    edge_pairs = {(edge["from"], edge["to"]) for edge in document["edges"]}
    assert len(node_ids) == 9
    assert len(edge_pairs) == 13

    db_path = tmp_path / "state.db"
    _open_fresh_database(db_path).close()

    barrier = threading.Barrier(2, timeout=_RACE_WAIT_SECONDS)
    outcomes: dict[str, dict[str, object]] = {"first": {}, "second": {}}

    def run(name: str) -> None:
        connection = _open_fresh_database(db_path)
        try:
            events = EventStore(connection)
            barrier.wait(timeout=_RACE_WAIT_SECONDS)
            report = import_roadmap(
                connection,
                project_key=_PR2_PROJECT,
                document=document,
                events=events,
            )
            outcomes[name]["report"] = report
        except BaseException as error:  # pragma: no cover - failure path
            outcomes[name]["error"] = error
        finally:
            connection.close()

    thread_a = threading.Thread(target=run, args=("first",), name="pr2-import-a")
    thread_b = threading.Thread(target=run, args=("second",), name="pr2-import-b")
    thread_a.start()
    thread_b.start()
    thread_a.join(timeout=_RACE_WAIT_SECONDS * 2)
    thread_b.join(timeout=_RACE_WAIT_SECONDS * 2)
    assert not thread_a.is_alive(), "first import thread never finished"
    assert not thread_b.is_alive(), "second import thread never finished"

    assert "error" not in outcomes["first"], outcomes["first"].get("error")
    assert "error" not in outcomes["second"], outcomes["second"].get("error")

    report_a = outcomes["first"]["report"]
    report_b = outcomes["second"]["report"]

    did_work = [
        r for r in (report_a, report_b) if r.nodes_upserted or r.edges_upserted
    ]
    no_op = [
        r
        for r in (report_a, report_b)
        if not r.nodes_upserted and not r.edges_upserted
    ]
    assert len(did_work) == 1, (
        "expected exactly one of the two overlapping imports to have "
        "upserted anything"
    )
    assert len(no_op) == 1, (
        "expected exactly one of the two overlapping imports to have "
        "upserted nothing"
    )

    winner = did_work[0]
    loser = no_op[0]
    assert set(winner.nodes_upserted) == node_ids
    assert set(winner.edges_upserted) == {f"{a}->{b}" for a, b in edge_pairs}
    assert set(loser.unchanged) == node_ids | {f"{a}->{b}" for a, b in edge_pairs}

    verify = _open_fresh_database(db_path)
    try:
        assert (
            verify.scalar(
                "SELECT count(*) FROM work_nodes WHERE project_key = ?",
                (_PR2_PROJECT,),
            )
            == 9
        )
        assert (
            verify.scalar(
                "SELECT count(*) FROM work_edges WHERE project_key = ?",
                (_PR2_PROJECT,),
            )
            == 13
        )
        event_rows = verify.execute(
            "SELECT event_type, payload_json FROM events"
        ).fetchall()
    finally:
        verify.close()

    node_upserted_events = 0
    edge_upserted_events = 0
    for row in event_rows:
        payload = json.loads(row["payload_json"])
        if payload.get("project_key") != _PR2_PROJECT:
            continue
        if row["event_type"] == "work_graph.node_upserted":
            node_upserted_events += 1
        elif row["event_type"] == "work_graph.edge_upserted":
            edge_upserted_events += 1

    assert node_upserted_events == 9
    assert edge_upserted_events == 13


def test_import_rolls_back_entirely_when_last_edge_names_unknown_roadmap_node(
    database: Database,
) -> None:
    """A document whose earlier nodes are individually valid still
    leaves zero durable rows and zero events when its LAST edge names
    an unknown ``roadmap:`` node -- proving validation and every write
    share one transaction rather than partially committing the nodes
    that came before the bad edge."""

    events = EventStore(database)
    document = {
        "project_key": PROJECT,
        "nodes": [
            {"node_id": "roadmap:first", "title": "First"},
            {"node_id": "roadmap:second", "title": "Second"},
        ],
        "edges": [
            {"from": "roadmap:first", "to": "roadmap:second"},
            {"from": "roadmap:second", "to": "roadmap:does-not-exist"},
        ],
    }

    with pytest.raises(WorkGraphImportError):
        import_roadmap(database, project_key=PROJECT, document=document, events=events)

    assert event_count(database) == 0
    assert database.scalar("SELECT count(*) FROM work_nodes") == 0
    assert database.scalar("SELECT count(*) FROM work_edges") == 0


def test_upsert_node_refuses_to_move_a_node_to_a_different_project(
    database: Database,
) -> None:
    """``WorkGraphStore.upsert_node`` refuses -- and changes nothing --
    when the caller names a project different from the one the node is
    already durably filed under."""

    events = EventStore(database)
    store = WorkGraphStore(database, events=events)
    store.upsert_node(node_id="roadmap:shared", project_key=PROJECT, title="Shared")
    count_before = event_count(database)

    with pytest.raises(ValueError) as excinfo:
        store.upsert_node(
            node_id="roadmap:shared", project_key="other-project", title="Renamed"
        )
    assert str(excinfo.value) == (
        "work_graph store: roadmap node 'roadmap:shared' belongs to "
        f"project {PROJECT!r}; refusing to move it to 'other-project'"
    )

    row = database.execute(
        "SELECT project_key, title FROM work_nodes WHERE node_id = 'roadmap:shared'"
    ).fetchone()
    assert row["project_key"] == PROJECT
    assert row["title"] == "Shared"
    assert event_count(database) == count_before


def test_cli_upsert_node_project_pin_refusal_exits_2(
    configured_repo: tuple[Path, Path],
) -> None:
    """The CLI ``work-graph upsert-node`` surfaces the store's project-
    pin ``ValueError`` the same way it surfaces every other validation
    error from that command: printed to stderr, prefixed with the
    command name, exit code 2."""

    arguments = base_arguments(configured_repo)
    first = invoke(
        [
            *arguments,
            "graph",
            "upsert-node",
            "--project",
            "demo",
            "--node-id",
            "roadmap:pinned",
            "--title",
            "Pinned",
        ]
    )
    assert first.exit_code == 0, first.output

    second = invoke(
        [
            *arguments,
            "graph",
            "upsert-node",
            "--project",
            "other-project",
            "--node-id",
            "roadmap:pinned",
            "--title",
            "Pinned Elsewhere",
        ]
    )
    assert second.exit_code == 2
    assert second.stderr.strip() == (
        "work-graph upsert-node: work_graph store: roadmap node "
        "'roadmap:pinned' belongs to project 'demo'; refusing to move "
        "it to 'other-project'"
    )


# --- Sol correction 93638ab7 (INFRA-265): edges are project-pinned too -----


def test_upsert_edge_refuses_to_move_an_edge_to_a_different_project(
    database: Database,
) -> None:
    """``work_edges`` is globally keyed by ``(from_node, to_node)``; an
    ``issue:``/``packet:`` pair already durable for project A must never
    be re-homed by project B -- refuse, leave A's row untouched, append
    no event."""

    events = EventStore(database)
    store = WorkGraphStore(database, events=events)
    store.upsert_edge(
        from_node="issue:OLD-1", to_node="packet:aaaa", project_key=PROJECT
    )
    count_before = event_count(database)

    with pytest.raises(ValueError) as excinfo:
        store.upsert_edge(
            from_node="issue:OLD-1", to_node="packet:aaaa", project_key="other-project"
        )
    assert str(excinfo.value) == (
        "work_graph store: edge 'issue:OLD-1' -> 'packet:aaaa' belongs to "
        f"project {PROJECT!r}; refusing to move it to 'other-project'"
    )

    rows = database.execute(
        "SELECT project_key FROM work_edges "
        "WHERE from_node = 'issue:OLD-1' AND to_node = 'packet:aaaa'"
    ).fetchall()
    assert [str(row["project_key"]) for row in rows] == [PROJECT]
    assert event_count(database) == count_before


def test_import_refuses_an_edge_pair_already_durable_for_another_project(
    database: Database,
) -> None:
    """Project B's document names the exact ``issue:``/``packet:`` edge
    project A already holds: the import refuses as a zero-write
    ``WorkGraphImportError`` -- A keeps its edge, B gains no node and no
    edge, and nothing is journaled."""

    events = EventStore(database)
    store = WorkGraphStore(database, events=events)
    store.upsert_edge(
        from_node="issue:OLD-1", to_node="packet:bbbb", project_key=PROJECT
    )
    count_before = event_count(database)
    document = {
        "project_key": "other-project",
        "nodes": [{"node_id": "roadmap:b-only", "title": "B only"}],
        "edges": [
            {"from": "roadmap:b-only", "to": "issue:OLD-9"},
            {"from": "issue:OLD-1", "to": "packet:bbbb"},
        ],
    }

    with pytest.raises(WorkGraphImportError) as excinfo:
        import_roadmap(
            database,
            project_key="other-project",
            document=document,
            events=EventStore(database),
        )
    assert "belongs to project" in str(excinfo.value)

    owner = database.execute(
        "SELECT project_key FROM work_edges "
        "WHERE from_node = 'issue:OLD-1' AND to_node = 'packet:bbbb'"
    ).fetchone()
    assert str(owner["project_key"]) == PROJECT
    assert (
        database.execute(
            "SELECT COUNT(*) FROM work_nodes WHERE project_key = 'other-project'"
        ).fetchone()[0]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM work_edges WHERE project_key = 'other-project'"
        ).fetchone()[0]
        == 0
    )
    assert event_count(database) == count_before


def test_cli_upsert_edge_project_pin_refusal_exits_2(
    configured_repo: tuple[Path, Path],
) -> None:
    arguments = base_arguments(configured_repo)
    first = invoke(
        [
            *arguments,
            "graph",
            "upsert-edge",
            "--project",
            "demo",
            "--from",
            "issue:OLD-1",
            "--to",
            "packet:cccc",
        ]
    )
    assert first.exit_code == 0, first.output

    second = invoke(
        [
            *arguments,
            "graph",
            "upsert-edge",
            "--project",
            "other",
            "--from",
            "issue:OLD-1",
            "--to",
            "packet:cccc",
        ]
    )
    assert second.exit_code == 2
    assert "work-graph upsert-edge: work_graph store: edge" in second.stderr
    assert "belongs to project 'demo'" in second.stderr
