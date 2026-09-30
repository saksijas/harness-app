"""INFRA-399 slice A -- work-graph edge hygiene, at the real entry point.

Two halves, both exercised through ``cli.main``:

* ``work-graph upsert-edge`` now refuses a malformed endpoint by SHAPE
  (``<namespace>:<identifier>``) with zero writes, which is exactly what
  would have stopped the six dangling rows a shell word-splitting
  mistake planted in project ``agent-orchestration``.
* ``work-graph remove-edge`` is the clearing command for rows that are
  ALREADY malformed, so it deliberately does not run that check.

The accept side is proved by enumeration, not by example: every node-id
constructor the code base mints (``issue_node_id``, ``packet_node_id``,
``roadmap_node_id`` in ``project_work_graph``) plus every node id in the
checked-in roadmap documents must still be accepted.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.project_work_graph import (
    MalformedNodeId,
    issue_node_id,
    packet_node_id,
    roadmap_node_id,
)
from tests.test_cli import base_arguments, invoke

PROJECT = "demo"

#: The six rows the operator must remove from the live
#: ``agent-orchestration`` graph after this lands (from the INFRA-399
#: diagnosis). ``from_node`` carries a space; ``to_node`` is a slug
#: truncated to a trailing '-' (its identifier is ``ao-`` -- NOT empty,
#: which is why the shape rule has to require an alphanumeric last
#: character rather than merely a non-empty identifier).
LIVE_BAD_EDGES: tuple[tuple[str, str], ...] = (
    ("roadmap:ao-393 394", "roadmap:ao-"),
    ("roadmap:ao-393 396", "roadmap:ao-"),
    ("roadmap:ao-393 398", "roadmap:ao-"),
    ("roadmap:ao-395 397", "roadmap:ao-"),
    ("roadmap:ao-395 399", "roadmap:ao-"),
    ("roadmap:ao-396 397", "roadmap:ao-"),
)

_ROADMAP_DIR = Path(__file__).resolve().parents[1] / "docs" / "roadmap"

#: The node-id shapes the LIVE graph is actually made of.
#:
#: The checked-in roadmap documents are two-segment only, so a corpus
#: built from them alone (the first version of this file) contained zero
#: instances of the dominant production shape and could not see a check
#: that refused it. These come from a read-only SHAPE survey of the live
#: ``work_nodes`` / ``work_edges`` / ``work_node_bindings`` id columns --
#: shapes only, rebuilt here from generic values; no live id is copied.
#:
#: The shapes, most common first:
#:
#: * ``roadmap:<project>:<slug>`` -- the dominant roadmap id. 74% of live
#:   ``work_edges`` rows have at least one endpoint with this second colon.
#: * a THREE-colon roadmap id (a slug with its own sub-path).
#: * ``packet:<segment>:<identifier>`` -- a multi-segment packet id.
#: * ``packet:<32 hex>`` -- ``packet_node_id(uuid4().hex)``.
#: * ``issue:<KEY-123>`` -- a Linear identifier.
LIVE_NODE_ID_SHAPES: tuple[str, ...] = (
    "roadmap:pr2:1all-3046",
    "roadmap:agent-orchestration:infra-215-wiring-candidate",
    "roadmap:demo:children:1abc-1234",
    "packet:toolu:01abc",
    "packet:0f3c9a2b4d6e8017293a4b5c6d7e8f90",
    "issue:INFRA-123",
)


def _state_db(configured_repo: tuple[Path, Path]) -> Path:
    return configured_repo[1] / "state.db"


def _edge_rows(configured_repo: tuple[Path, Path]) -> list[tuple]:
    """Every ``work_edges`` row, whole, in a stable order."""

    database = Database.open(_state_db(configured_repo))
    try:
        return [
            tuple(row)
            for row in database.execute(
                "SELECT from_node, to_node, project_key, kind, created_at "
                "FROM work_edges ORDER BY from_node, to_node, kind"
            ).fetchall()
        ]
    finally:
        database.close()


def _event_count(configured_repo: tuple[Path, Path]) -> int:
    database = Database.open(_state_db(configured_repo))
    try:
        return int(database.scalar("SELECT count(*) FROM events"))
    finally:
        database.close()


def _insert_raw_edge(
    configured_repo: tuple[Path, Path],
    *,
    from_node: str,
    to_node: str,
    project_key: str = PROJECT,
    kind: str = "prerequisite",
) -> None:
    """Plant a row the way the un-validated writer planted the live six.

    The store now refuses this shape, so the only honest way to
    reproduce the damage ``remove-edge`` exists to clear is to write the
    row underneath it.
    """

    database = Database.open(_state_db(configured_repo))
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges("
                "from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    from_node,
                    to_node,
                    project_key,
                    kind,
                    "2026-09-20T18:09:21.755617+00:00",
                ),
            )
    finally:
        database.close()


def _seed_node(
    configured_repo: tuple[Path, Path], node_id: str, *, project: str = PROJECT
) -> None:
    result = invoke(
        [
            *base_arguments(configured_repo),
            "graph",
            "upsert-node",
            "--project",
            project,
            "--node-id",
            node_id,
            "--title",
            f"node {node_id}",
        ]
    )
    assert result.exit_code == 0, result.output


def _seed_roadmap_endpoints(
    configured_repo: tuple[Path, Path],
    node_ids: tuple[str, ...],
    *,
    project: str = PROJECT,
) -> None:
    """Make every ``roadmap:`` id among ``node_ids`` durable for the
    project -- correction 66f453ee (P2): the ``upsert-edge`` handler now
    requires it. ``issue:``/``packet:`` ids are skipped: ``work_nodes``
    never holds them and they stay exempt from the existence check."""

    for node_id in node_ids:
        if node_id.startswith("roadmap:"):
            _seed_node(configured_repo, node_id, project=project)


def _upsert_edge(
    configured_repo: tuple[Path, Path],
    from_node: str,
    to_node: str,
    *,
    project: str = PROJECT,
):
    return invoke(
        [
            *base_arguments(configured_repo),
            "graph",
            "upsert-edge",
            "--project",
            project,
            "--from",
            from_node,
            "--to",
            to_node,
        ]
    )


def _remove_edge(
    configured_repo: tuple[Path, Path],
    from_node: str,
    to_node: str,
    *,
    project: str = PROJECT,
    kind: str | None = None,
):
    arguments = [
        *base_arguments(configured_repo),
        "graph",
        "remove-edge",
        "--project",
        project,
        "--from",
        from_node,
        "--to",
        to_node,
    ]
    if kind is not None:
        arguments += ["--kind", kind]
    return invoke([*arguments, "--json"])


def _show(configured_repo: tuple[Path, Path], *, project: str = PROJECT) -> dict:
    result = invoke(
        [
            *base_arguments(configured_repo),
            "graph",
            "show",
            "--project",
            project,
            "--json",
        ]
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _legitimate_node_ids() -> list[str]:
    """Every node-id shape this code base actually mints.

    Sources, exhaustively: the three constructors in
    ``project_work_graph`` (``issue_node_id``, ``packet_node_id``,
    ``roadmap_node_id``) fed real inputs -- Linear issue identifiers,
    ``uuid4().hex`` packet ids, roadmap slugs -- plus every node id that
    appears in the checked-in roadmap documents (which is what
    ``work-graph import`` writes), plus :data:`LIVE_NODE_ID_SHAPES`, the
    shapes the live graph is actually made of.

    The constructors themselves constrain NOTHING (they are f-strings
    over a caller-supplied slug), so the checked-in documents are not a
    sufficient sample: they are two-segment only, while the live
    population is dominated by ``roadmap:<project>:<slug>``.
    """

    ids = [
        *LIVE_NODE_ID_SHAPES,
        issue_node_id("INFRA-399"),
        issue_node_id("ENG-1"),
        issue_node_id("INFRA-371-canon-a"),
        packet_node_id(uuid.uuid4().hex),
        packet_node_id("2f1c9ab4"),
        roadmap_node_id("ao-393"),
        roadmap_node_id("infra-215-wiring-candidate"),
        roadmap_node_id("m4"),
    ]
    for path in sorted(_ROADMAP_DIR.glob("*.work-graph.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        for node in document.get("nodes", []):
            ids.append(str(node["node_id"]))
        for edge in document.get("edges", []):
            ids.append(str(edge["from"]))
            ids.append(str(edge["to"]))
    # Deduplicate, keep a deterministic order.
    return sorted(set(ids))


@pytest.mark.parametrize(("from_node", "to_node"), LIVE_BAD_EDGES)
def test_cli_upsert_edge_refuses_the_six_live_malformed_pairs_with_zero_writes(
    configured_repo: tuple[Path, Path], from_node: str, to_node: str
) -> None:
    """Each historical argument pair now refuses at exit 2 and writes
    nothing at all: not the edge row, not an event."""

    _seed_node(configured_repo, "roadmap:ao-393")
    rows_before = _edge_rows(configured_repo)
    events_before = _event_count(configured_repo)

    result = _upsert_edge(configured_repo, from_node, to_node)

    assert result.exit_code == 2, result.output
    assert "work-graph upsert-edge: work_graph store:" in result.stderr
    assert repr(from_node) in result.stderr
    assert "is not a node id" in result.stderr
    assert "<namespace>:<identifier>" in result.stderr
    # Zero writes -- whole rows, and the event total.
    assert _edge_rows(configured_repo) == rows_before
    assert _event_count(configured_repo) == events_before


def test_cli_upsert_edge_refuses_an_empty_identifier(
    configured_repo: tuple[Path, Path],
) -> None:
    """``roadmap:ao-`` -- a well-formed namespace with nothing after the
    colon -- is refused as the ``--to`` endpoint too, with zero writes."""

    rows_before = _edge_rows(configured_repo)
    events_before = _event_count(configured_repo)

    result = _upsert_edge(configured_repo, "roadmap:ao-393", "roadmap:ao-")

    assert result.exit_code == 2, result.output
    assert "'roadmap:ao-'" in result.stderr
    assert "is not a node id" in result.stderr
    assert _edge_rows(configured_repo) == rows_before
    assert _event_count(configured_repo) == events_before


def test_cli_upsert_edge_still_accepts_every_minted_node_id_shape(
    configured_repo: tuple[Path, Path],
) -> None:
    """The regression this check must never cause: every id shape the
    constructors mint, and every id in the checked-in roadmap documents,
    is still accepted -- as ``--from`` and as ``--to``.

    Correction 66f453ee (P2): a ``roadmap:`` endpoint must now be a node
    of the project, so each one is seeded first with the very command
    the refusal names. ``issue:``/``packet:`` endpoints are still
    accepted with no row at all."""

    legitimate = _legitimate_node_ids()
    assert len(legitimate) >= 35, legitimate
    # Corpus-composition guard: a corpus of only two-segment ids cannot
    # see a check that refuses the dominant production shape.
    assert [i for i in legitimate if i.count(":") == 2], legitimate
    assert [i for i in legitimate if i.count(":") == 3], legitimate

    for index, node_id in enumerate(legitimate):
        _seed_roadmap_endpoints(
            configured_repo,
            (
                node_id,
                f"roadmap:infra-399-sink-{index}",
                f"roadmap:infra-399-source-{index}",
            ),
        )
        as_from = _upsert_edge(
            configured_repo, node_id, f"roadmap:infra-399-sink-{index}"
        )
        assert as_from.exit_code == 0, (node_id, as_from.output, as_from.stderr)
        as_to = _upsert_edge(
            configured_repo, f"roadmap:infra-399-source-{index}", node_id
        )
        assert as_to.exit_code == 0, (node_id, as_to.output, as_to.stderr)

    stored = {(row[0], row[1]) for row in _edge_rows(configured_repo)}
    for index, node_id in enumerate(legitimate):
        assert (node_id, f"roadmap:infra-399-sink-{index}") in stored
        assert (f"roadmap:infra-399-source-{index}", node_id) in stored


@pytest.mark.parametrize("node_id", LIVE_NODE_ID_SHAPES)
def test_cli_upsert_edge_accepts_every_live_production_shape(
    configured_repo: tuple[Path, Path], node_id: str
) -> None:
    """The regression Critical 1 caught: each shape the LIVE graph is
    made of -- multi-segment roadmap ids, a three-colon id, a
    multi-segment packet id, ``packet:<32 hex>``, ``issue:<KEY-123>`` --
    is ACCEPTED through the real command, as ``--from`` and as ``--to``,
    and the row lands."""

    _seed_roadmap_endpoints(
        configured_repo, (node_id, "roadmap:demo:sink-1", "roadmap:demo:source-1")
    )
    as_from = _upsert_edge(configured_repo, node_id, "roadmap:demo:sink-1")
    assert as_from.exit_code == 0, (as_from.output, as_from.stderr)
    as_to = _upsert_edge(configured_repo, "roadmap:demo:source-1", node_id)
    assert as_to.exit_code == 0, (as_to.output, as_to.stderr)

    stored = {(row[0], row[1]) for row in _edge_rows(configured_repo)}
    assert (node_id, "roadmap:demo:sink-1") in stored
    assert ("roadmap:demo:source-1", node_id) in stored


@pytest.mark.parametrize(
    ("from_node", "to_node"),
    (
        ("roadmap:ao-393 394", "roadmap:demo:pr2:ok-1"),
        ("roadmap:demo:pr2:ok-2", "roadmap:ao-"),
        # Correction 66f453ee P1: a TRAILING NEWLINE. Python's `$`
        # matches just before one, so `.match` accepted this id -- and
        # an unsplit shell argument is exactly how the six live rows
        # were planted.
        ("roadmap:ao-394\n", "roadmap:demo:pr2:ok-3"),
        ("roadmap:demo:pr2:ok-4", "roadmap:ao-394\n"),
    ),
)
def test_cli_upsert_edge_still_refuses_the_bad_shapes_beside_a_good_one(
    configured_repo: tuple[Path, Path], from_node: str, to_node: str
) -> None:
    """Widening the identifier charset to allow ``:`` must not widen it
    to allow the two shapes this check exists for: a whitespace split and
    a trailing separator are still refused with ZERO writes, even when
    the other endpoint is a perfectly good multi-segment id."""

    rows_before = _edge_rows(configured_repo)
    events_before = _event_count(configured_repo)

    result = _upsert_edge(configured_repo, from_node, to_node)

    assert result.exit_code == 2, result.output
    assert "is not a node id" in result.stderr
    assert _edge_rows(configured_repo) == rows_before
    assert _event_count(configured_repo) == events_before


# ---------------------------------------------------------------------------
# Correction 66f453ee P2: the ticket's EXISTENCE criterion. A `roadmap:`
# endpoint that is not a node of `--project` is refused by the
# `upsert-edge` HANDLER, reusing the importer's INFRA-265 predicate
# (`work_graph_cli.unresolved_roadmap_endpoint`). `issue:`/`packet:`
# endpoints stay exempt: both are derived live and routinely named ahead
# of the row that satisfies them.
# ---------------------------------------------------------------------------


def test_cli_upsert_edge_refuses_a_dangling_roadmap_pair_with_zero_writes(
    configured_repo: tuple[Path, Path],
) -> None:
    """The Reviewer's reproduction: neither endpoint is a node of the
    project, yet the edge was written. It is now refused, typed, exit 2,
    with zero writes, naming the command that clears it."""

    rows_before = _edge_rows(configured_repo)
    events_before = _event_count(configured_repo)

    result = _upsert_edge(
        configured_repo, "roadmap:no-such-node", "roadmap:also-missing"
    )

    assert result.exit_code == 2, result.output
    assert "work-graph upsert-edge:" in result.stderr
    assert "'roadmap:no-such-node'" in result.stderr
    assert "is not a roadmap node of project 'demo'" in result.stderr
    assert "work-graph upsert-node" in result.stderr
    assert _edge_rows(configured_repo) == rows_before
    assert _event_count(configured_repo) == events_before


def test_cli_upsert_edge_refuses_a_truncated_roadmap_endpoint(
    configured_repo: tuple[Path, Path],
) -> None:
    """The realistic failure the shape check could never see: a
    truncation that still ends on an alphanumeric (`roadmap:ao-39` for
    `roadmap:ao-393`) passes every shape rule and is caught only by
    existence."""

    _seed_node(configured_repo, "roadmap:ao-393")
    rows_before = _edge_rows(configured_repo)
    events_before = _event_count(configured_repo)

    result = _upsert_edge(configured_repo, "roadmap:ao-393", "roadmap:ao-39")

    assert result.exit_code == 2, result.output
    assert "'roadmap:ao-39'" in result.stderr
    assert "is not a roadmap node of project 'demo'" in result.stderr
    assert _edge_rows(configured_repo) == rows_before
    assert _event_count(configured_repo) == events_before


def test_cli_upsert_edge_accepts_a_roadmap_endpoint_once_the_node_exists(
    configured_repo: tuple[Path, Path],
) -> None:
    """The clearing action in the refusal message actually clears it:
    add the node with ``work-graph upsert-node``, re-run, the row
    lands."""

    _seed_node(configured_repo, "roadmap:ao-393")
    refused = _upsert_edge(configured_repo, "roadmap:ao-393", "roadmap:ao-394")
    assert refused.exit_code == 2, refused.output

    _seed_node(configured_repo, "roadmap:ao-394")
    accepted = _upsert_edge(configured_repo, "roadmap:ao-393", "roadmap:ao-394")

    assert accepted.exit_code == 0, accepted.output
    stored = {(row[0], row[1]) for row in _edge_rows(configured_repo)}
    assert ("roadmap:ao-393", "roadmap:ao-394") in stored


def test_cli_upsert_edge_still_accepts_issue_and_packet_endpoints(
    configured_repo: tuple[Path, Path],
) -> None:
    """`issue:` and `packet:` endpoints are exempt from the existence
    check, exactly as in the importer: `work_nodes` only ever holds
    `roadmap:` rows, so requiring one would refuse every legitimate
    packet -> issue parent edge."""

    _seed_node(configured_repo, "roadmap:ao-393")

    pairs = (
        ("issue:INFRA-399", "packet:0f3c9a2b4d6e8017293a4b5c6d7e8f90"),
        ("packet:toolu:01abc", "roadmap:ao-393"),
        ("roadmap:ao-393", "issue:INFRA-427"),
    )
    for from_node, to_node in pairs:
        result = _upsert_edge(configured_repo, from_node, to_node)
        assert result.exit_code == 0, (from_node, to_node, result.stderr)

    stored = {(row[0], row[1]) for row in _edge_rows(configured_repo)}
    for pair in pairs:
        assert pair in stored


def test_cli_upsert_edge_scopes_existence_to_the_named_project(
    configured_repo: tuple[Path, Path],
) -> None:
    """A roadmap node durable for ANOTHER project does not satisfy this
    project's endpoint -- the predicate reads `work_nodes` for
    `--project`, like the importer's snapshot."""

    _seed_node(configured_repo, "roadmap:elsewhere-only", project="other")
    rows_before = _edge_rows(configured_repo)
    events_before = _event_count(configured_repo)

    result = _upsert_edge(
        configured_repo, "roadmap:elsewhere-only", "issue:INFRA-399"
    )

    assert result.exit_code == 2, result.output
    assert "'roadmap:elsewhere-only'" in result.stderr
    assert "is not a roadmap node of project 'demo'" in result.stderr
    assert _edge_rows(configured_repo) == rows_before
    assert _event_count(configured_repo) == events_before


def _node_rows(configured_repo: tuple[Path, Path]) -> list[tuple]:
    """Every ``work_nodes`` row, whole, in a stable order."""

    database = Database.open(_state_db(configured_repo))
    try:
        return [
            tuple(row)
            for row in database.execute(
                "SELECT node_id, project_key, title FROM work_nodes "
                "ORDER BY project_key, node_id"
            ).fetchall()
        ]
    finally:
        database.close()


def test_cli_upsert_edge_refuses_a_foreign_owned_pair_without_naming_upsert_node(
    configured_repo: tuple[Path, Path],
) -> None:
    """Critique 93270824 MINOR-2: a cross-project retarget must refuse
    as FOREIGN-OWNED, not as a missing node.

    The pair is already durable under project ``other``. Its endpoints
    are not nodes of ``demo``, so the existence check used to fire
    first and the refusal named
    ``work-graph upsert-node --project demo --node-id <endpoint>``. An
    agent that follows a named clearing command would write those junk
    nodes into ``demo`` -- and the re-run then refuses anyway with
    ``WorkEdgeForeignOwner``, because the pair simply is not ``demo``'s
    to move. The ownership proof now runs first, in the same
    transaction, so the refusal an operator sees is the one that is
    actually true and it names no command that would make things
    worse."""

    _seed_node(configured_repo, "roadmap:shared-from", project="other")
    _seed_node(configured_repo, "roadmap:shared-to", project="other")
    owned = _upsert_edge(
        configured_repo,
        "roadmap:shared-from",
        "roadmap:shared-to",
        project="other",
    )
    assert owned.exit_code == 0, owned.output
    rows_before = _edge_rows(configured_repo)
    nodes_before = _node_rows(configured_repo)
    events_before = _event_count(configured_repo)

    result = _upsert_edge(
        configured_repo, "roadmap:shared-from", "roadmap:shared-to"
    )

    assert result.exit_code == 2, result.output
    assert "belongs to project 'other'" in result.stderr
    assert "refusing to move it to 'demo'" in result.stderr
    # The junk-node command is not named, so following the refusal
    # cannot create a node that does not help.
    assert "upsert-node" not in result.stderr
    assert "is not a roadmap node of project" not in result.stderr
    assert _edge_rows(configured_repo) == rows_before
    assert _node_rows(configured_repo) == nodes_before
    assert _event_count(configured_repo) == events_before


def test_cli_import_of_a_multi_segment_roadmap_document_succeeds(
    configured_repo: tuple[Path, Path], tmp_path: Path
) -> None:
    """The importer is the second caller of the shape check, and it
    refuses the WHOLE document on a single bad endpoint (one
    transaction, ``ValueError`` -> ``WorkGraphImportError``). A roadmap
    document written the way live roadmaps are -- three-segment node ids
    -- must import cleanly, nodes and edges."""

    document = {
        "project_key": PROJECT,
        "nodes": [
            {
                "node_id": "roadmap:demo:step-one",
                "title": "Step one",
                "deliverable": "first",
                "authorized": True,
                "optional": False,
                "state": "planned",
            },
            {
                "node_id": "roadmap:demo:step-two",
                "title": "Step two",
                "deliverable": "second",
                "authorized": True,
                "optional": False,
                "state": "planned",
            },
        ],
        "edges": [
            {"from": "roadmap:demo:step-one", "to": "roadmap:demo:step-two"}
        ],
    }
    path = tmp_path / "demo.work-graph.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    result = invoke(
        [
            *base_arguments(configured_repo),
            "graph",
            "import",
            "--project",
            PROJECT,
            "--file",
            str(path),
            "--json",
        ]
    )
    assert result.exit_code == 0, (result.output, result.stderr)
    report = json.loads(result.stdout)
    assert len(report["nodes_upserted"]) == 2, report
    assert len(report["edges_upserted"]) == 1, report

    assert [(row[0], row[1]) for row in _edge_rows(configured_repo)] == [
        ("roadmap:demo:step-one", "roadmap:demo:step-two")
    ]


def test_node_id_shapes_from_every_constructor_pass_the_store_check() -> None:
    """The same enumeration, asserted against the store-level check
    itself, so a future constructor that mints a new shape fails here
    loudly rather than in a CLI refusal somewhere downstream."""

    from hermes_orchestrator.project_work_graph import assert_node_id_shape

    for node_id in _legitimate_node_ids():
        assert_node_id_shape(node_id, field="from_node")

    for bad in (
        "roadmap:ao-393 394",  # the shell split
        "roadmap:ao-",  # the truncated slug -- identifier is NOT empty
        "roadmap:",  # identifier genuinely empty
        "",
        "roadmap",  # no namespace separator
        ":x",  # empty namespace
        "Roadmap:x",  # namespace is lowercase
        "roadmap:-x",  # identifier starts on a separator
        "roadmap:a b",
        "roadmap:a\tb",
        # Correction 66f453ee P1: `$` matches before a trailing
        # newline, so this passed `.match` -- it must not pass
        # `.fullmatch`.
        "roadmap:ao-394\n",
        "roadmap:ao-394\n\n",
    ):
        with pytest.raises(MalformedNodeId):
            assert_node_id_shape(bad, field="from_node")


def test_cli_remove_edge_clears_a_malformed_row_the_reader_tolerated(
    configured_repo: tuple[Path, Path],
) -> None:
    """The whole point of the command: the six planted rows read
    harmlessly before removal, are removed one by one, and are gone from
    the graph afterwards -- with the reader never crashing on either
    side of the removal."""

    _seed_node(configured_repo, "roadmap:ao-393")
    for from_node, to_node in LIVE_BAD_EDGES:
        _insert_raw_edge(configured_repo, from_node=from_node, to_node=to_node)

    # The reader tolerates the malformed rows already present.
    before = _show(configured_repo)
    listed_before = {
        (edge["from_node"], edge["to_node"]) for edge in before["graph"]["edges"]
    }
    assert set(LIVE_BAD_EDGES) <= listed_before

    for from_node, to_node in LIVE_BAD_EDGES:
        events_before = _event_count(configured_repo)
        result = _remove_edge(configured_repo, from_node, to_node)
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload == {
            "from_node": from_node,
            "to_node": to_node,
            "kind": "prerequisite",
            "project_key": PROJECT,
            "removed": True,
        }
        # Exactly one journal event per real removal -- the one
        # ``remove_edge_in`` already emits, none added.
        assert _event_count(configured_repo) == events_before + 1

    assert _edge_rows(configured_repo) == []
    after = _show(configured_repo)
    listed_after = {
        (edge["from_node"], edge["to_node"]) for edge in after["graph"]["edges"]
    }
    assert listed_after & set(LIVE_BAD_EDGES) == set()


def test_cli_remove_edge_of_an_absent_edge_is_an_idempotent_no_op(
    configured_repo: tuple[Path, Path],
) -> None:
    """Removing twice is a no-op, not a refusal: exit 0,
    ``removed: false``, no second event -- so a cleanup run can safely be
    repeated and never needs a clearing command of its own."""

    _insert_raw_edge(
        configured_repo, from_node="roadmap:ao-393 394", to_node="roadmap:ao-"
    )

    first = _remove_edge(configured_repo, "roadmap:ao-393 394", "roadmap:ao-")
    assert first.exit_code == 0, first.output
    assert json.loads(first.stdout)["removed"] is True

    events_after_first = _event_count(configured_repo)
    second = _remove_edge(configured_repo, "roadmap:ao-393 394", "roadmap:ao-")
    assert second.exit_code == 0, second.output
    assert json.loads(second.stdout)["removed"] is False
    assert _event_count(configured_repo) == events_after_first
    assert _edge_rows(configured_repo) == []

    # An edge that never existed at all behaves identically.
    never = _remove_edge(configured_repo, "roadmap:never-a", "roadmap:never-b")
    assert never.exit_code == 0, never.output
    assert json.loads(never.stdout)["removed"] is False
    assert _event_count(configured_repo) == events_after_first


def test_cli_remove_edge_leaves_another_projects_edge_untouched(
    configured_repo: tuple[Path, Path],
) -> None:
    """``--project`` scopes the removal.

    Note the schema fact this test is shaped by: ``work_edges``'s
    identity is ``(from_node, to_node, kind)`` GLOBALLY (migration 0109)
    and ``assert_edge_pair_owner_in`` refuses a second project a pair
    another project owns, so two projects can never hold the *same*
    triple. "Another project's identical edge" is therefore proved the
    only way it can exist: the row is owned by ``demo`` and the removal
    names ``other`` -- a no-op that leaves the row byte for byte intact,
    and the owning project can still remove it afterwards.
    """

    _insert_raw_edge(
        configured_repo, from_node="roadmap:ao-393 394", to_node="roadmap:ao-"
    )
    rows_before = _edge_rows(configured_repo)
    events_before = _event_count(configured_repo)

    foreign = _remove_edge(
        configured_repo, "roadmap:ao-393 394", "roadmap:ao-", project="other"
    )
    assert foreign.exit_code == 0, foreign.output
    assert json.loads(foreign.stdout)["removed"] is False
    assert _edge_rows(configured_repo) == rows_before
    assert _event_count(configured_repo) == events_before

    owner = _remove_edge(configured_repo, "roadmap:ao-393 394", "roadmap:ao-")
    assert json.loads(owner.stdout)["removed"] is True
    assert _edge_rows(configured_repo) == []


def test_cli_remove_edge_only_touches_the_named_kind(
    configured_repo: tuple[Path, Path],
) -> None:
    """A ``parent`` fact and a ``prerequisite`` fact for the same
    endpoints are independent rows; removing one leaves the other."""

    pair = {"from_node": "packet:aaaa", "to_node": "issue:ENG-1"}
    _insert_raw_edge(configured_repo, **pair, kind="parent")
    _insert_raw_edge(configured_repo, **pair, kind="prerequisite")

    removed = _remove_edge(
        configured_repo, pair["from_node"], pair["to_node"], kind="prerequisite"
    )
    assert json.loads(removed.stdout)["removed"] is True

    remaining = _edge_rows(configured_repo)
    assert [(row[0], row[1], row[3]) for row in remaining] == [
        ("packet:aaaa", "issue:ENG-1", "parent")
    ]


def test_cli_remove_edge_no_op_names_the_owning_project(
    configured_repo: tuple[Path, Path],
) -> None:
    """A cleanup run against the wrong ``--project`` must not read as
    "already clean": still exit 0 and ``removed: false``, but the
    message says which project does own that edge."""

    _insert_raw_edge(
        configured_repo,
        from_node="roadmap:demo:step-one",
        to_node="roadmap:demo:step-two",
    )
    rows_before = _edge_rows(configured_repo)
    events_before = _event_count(configured_repo)

    result = invoke(
        [
            *base_arguments(configured_repo),
            "graph",
            "remove-edge",
            "--project",
            "other",
            "--from",
            "roadmap:demo:step-one",
            "--to",
            "roadmap:demo:step-two",
        ]
    )
    assert result.exit_code == 0, result.output
    assert "no edge roadmap:demo:step-one -> roadmap:demo:step-two" in result.stdout
    assert "[prerequisite] in project other" in result.stdout
    assert f"that edge exists in project {PROJECT}" in result.stdout
    # Still a no-op: nothing removed, nothing journalled.
    assert _edge_rows(configured_repo) == rows_before
    assert _event_count(configured_repo) == events_before

    # And the JSON shape is unchanged.
    as_json = _remove_edge(
        configured_repo,
        "roadmap:demo:step-one",
        "roadmap:demo:step-two",
        project="other",
    )
    assert json.loads(as_json.stdout)["removed"] is False


def test_cli_remove_edge_no_op_names_the_kind_that_does_exist(
    configured_repo: tuple[Path, Path],
) -> None:
    """``--kind`` defaults to ``prerequisite``, so omitting it on a
    ``parent`` edge is a no-op. The message must say the pair exists
    under another kind rather than claim the edge is absent."""

    _insert_raw_edge(
        configured_repo,
        from_node="packet:0f3c9a2b4d6e8017293a4b5c6d7e8f90",
        to_node="issue:INFRA-123",
        kind="parent",
    )
    rows_before = _edge_rows(configured_repo)

    result = invoke(
        [
            *base_arguments(configured_repo),
            "graph",
            "remove-edge",
            "--project",
            PROJECT,
            "--from",
            "packet:0f3c9a2b4d6e8017293a4b5c6d7e8f90",
            "--to",
            "issue:INFRA-123",
        ]
    )
    assert result.exit_code == 0, result.output
    assert "that pair exists with kind parent" in result.stdout
    assert "--kind defaults to prerequisite" in result.stdout
    assert _edge_rows(configured_repo) == rows_before

    # Naming the kind removes it.
    removed = _remove_edge(
        configured_repo,
        "packet:0f3c9a2b4d6e8017293a4b5c6d7e8f90",
        "issue:INFRA-123",
        kind="parent",
    )
    assert json.loads(removed.stdout)["removed"] is True
    assert _edge_rows(configured_repo) == []


def test_cli_remove_edge_no_op_for_a_truly_absent_pair_says_only_that(
    configured_repo: tuple[Path, Path],
) -> None:
    """The plain absent case keeps its plain message -- no invented
    owner, no invented kind."""

    result = invoke(
        [
            *base_arguments(configured_repo),
            "graph",
            "remove-edge",
            "--project",
            PROJECT,
            "--from",
            "roadmap:demo:never-a",
            "--to",
            "roadmap:demo:never-b",
        ]
    )
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == (
        "no edge roadmap:demo:never-a -> roadmap:demo:never-b "
        f"[prerequisite] in project {PROJECT}"
    )


def test_remove_edge_never_validates_the_shape_it_is_clearing(
    configured_repo: tuple[Path, Path],
) -> None:
    """Belt and braces on the property that makes the command useful:
    the malformed endpoints reach ``remove_edge_in`` verbatim, and no
    ``MalformedNodeId`` is raised on the removal path."""

    _insert_raw_edge(
        configured_repo, from_node="roadmap:ao-395 399", to_node="roadmap:ao-"
    )
    result = _remove_edge(configured_repo, "roadmap:ao-395 399", "roadmap:ao-")
    assert result.exit_code == 0, result.stderr
    assert result.stderr == ""
    assert json.loads(result.stdout)["removed"] is True

    connection = sqlite3.connect(_state_db(configured_repo))
    try:
        payloads = [
            json.loads(row[0])
            for row in connection.execute(
                "SELECT payload_json FROM events "
                "WHERE event_type = 'work_graph.edge_removed'"
            ).fetchall()
        ]
    finally:
        connection.close()
    assert payloads == [
        {
            "from_node": "roadmap:ao-395 399",
            "to_node": "roadmap:ao-",
            "kind": "prerequisite",
            "project_key": PROJECT,
        }
    ]
