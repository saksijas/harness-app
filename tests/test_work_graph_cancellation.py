"""INFRA-609: a cancelled roadmap node never blocks live work.

Driven through the production entry points: ``work-graph set-state``
(the CLI handler over ``WorkGraphStore.set_state``), ``work-graph
reconcile`` (``graph_lifecycle.tick``) and ``work-graph linear-reconcile
--apply`` (``graph_plan_reconcile.apply_closable``). Fixtures are
schema-shaped rows with distinct node and issue ids and real timestamps.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import tick
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    cancellation_records,
)
from tests.test_cli import base_arguments, invoke
from tests.test_graph_plan_reconcile import (  # noqa: F401 - fixtures
    FakeIssue,
    FakeLinearReader,
    _no_real_keychain,
    _wire_linear,
    configured_repo_with_linear,
)

PROJECT = "demo"
NOW = datetime(2026, 9, 29, 9, 30, 0, tzinfo=UTC)


@pytest.fixture
def state(configured_repo: tuple[Path, Path]) -> Iterator[tuple[list[str], Database]]:
    _, state_dir = configured_repo
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        yield base_arguments(configured_repo), database
    finally:
        database.close()


def _store(database: Database) -> WorkGraphStore:
    return WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)


def _node(
    database: Database,
    node_id: str,
    issue_id: str,
    title: str,
    *,
    state: str = "planned",
    parked_reason: str | None = None,
) -> str:
    _store(database).upsert_node(
        node_id=node_id,
        project_key=PROJECT,
        title=title,
        issue_id=issue_id,
        state=state,
        parked_reason=parked_reason,
    )
    return node_id


def _edge(database: Database, from_node: str, to_node: str) -> None:
    _store(database).upsert_edge(
        from_node=from_node, to_node=to_node, project_key=PROJECT
    )


def _prerequisites(database: Database) -> set[tuple[str, str]]:
    rows = database.execute(
        "SELECT from_node, to_node FROM work_edges WHERE kind = 'prerequisite'"
    ).fetchall()
    return {(str(row["from_node"]), str(row["to_node"])) for row in rows}


def _events(database: Database, event_type: str | None = None) -> list[dict]:
    sql = "SELECT event_type, payload_json FROM events"
    params: tuple[str, ...] = ()
    if event_type is not None:
        sql += " WHERE event_type = ?"
        params = (event_type,)
    rows = database.execute(sql + " ORDER BY sequence", params).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def _row(database: Database, node_id: str) -> sqlite3.Row:
    return database.execute(
        "SELECT state, parked_reason, cancel_reason, replaced_by, cancelled_at, "
        "updated_at FROM work_nodes WHERE node_id = ?",
        (node_id,),
    ).fetchone()


def _set_state(arguments: list[str], node_id: str, *extra: str):
    return invoke(
        [
            *arguments,
            "work-graph",
            "set-state",
            "--project",
            PROJECT,
            "--node-id",
            node_id,
            "--state",
            "cancelled",
            *extra,
        ]
    )


def _seed_pr2(database: Database) -> dict[str, str]:
    """The three PR2 items the operator found stuck on 2026-09-29."""

    ids = {
        "sizers": _node(
            database,
            "roadmap:pr2-regenerate-sizers",
            "1ALL-3101",
            "Regenerate every sizer",
        ),
        "hydration": _node(
            database,
            "roadmap:pr2-verify-hydration",
            "1ALL-3102",
            "Verify source-driven hydration",
        ),
        "decls_dup": _node(
            database,
            "roadmap:pr2-table-decls-dup",
            "1ALL-3110",
            "tableDeclarations (duplicate)",
        ),
        "decls": _node(
            database,
            "roadmap:pr2-table-decls",
            "1ALL-3111",
            "tableDeclarations",
        ),
        "fleet": _node(
            database,
            "roadmap:pr2-fleet-migration",
            "1ALL-3112",
            "tableDeclarations fleet migration",
        ),
        "bridge_dup": _node(
            database,
            "roadmap:pr2-bridge-split-dup",
            "1ALL-3120",
            "Split the Bridge (duplicate)",
        ),
        "bridge": _node(
            database,
            "roadmap:pr2-bridge-split",
            "1ALL-3121",
            "Split the Bridge",
        ),
        "monolith": _node(
            database,
            "roadmap:pr2-delete-bridge-monolith",
            "1ALL-3122",
            "Delete the Bridge classic monolith",
        ),
    }
    _edge(database, ids["sizers"], ids["hydration"])
    _edge(database, ids["decls_dup"], ids["fleet"])
    _edge(database, ids["bridge_dup"], ids["monolith"])
    return ids


# --- the three PR2 cases, through ``work-graph set-state`` ---------------


def test_pr2_cancellations_release_every_stuck_dependant(state) -> None:
    arguments, database = state
    ids = _seed_pr2(database)

    obsolete = _set_state(
        arguments, ids["sizers"], "--cancel-reason", "obsolete", "--json"
    )
    assert obsolete.exit_code == 0, obsolete.output
    payload = json.loads(obsolete.stdout)
    assert payload["released_prerequisites"] == {
        "moved": [],
        "removed": [
            {
                "cancelled_node": ids["sizers"],
                "dependant": ids["hydration"],
                "reason": "obsolete",
                "replacement": None,
                "note": None,
                "fix": None,
            }
        ],
        "unresolved": [],
    }

    for dup, live, dependant in (
        ("decls_dup", "decls", "fleet"),
        ("bridge_dup", "bridge", "monolith"),
    ):
        moved = _set_state(
            arguments,
            ids[dup],
            "--cancel-reason",
            "duplicate",
            "--replaced-by",
            ids[live],
        )
        assert moved.exit_code == 0, moved.output
        assert (
            f"moved prerequisite {ids[dup]} -> {ids[dependant]} onto {ids[live]}"
            in moved.stdout
        )

    assert _prerequisites(database) == {
        (ids["decls"], ids["fleet"]),
        (ids["bridge"], ids["monolith"]),
    }
    released = _events(database, "work_graph.cancelled_prerequisite_released")
    assert [(e["action"], e["cancelled_node"]) for e in released] == [
        ("removed", ids["sizers"]),
        ("moved", ids["decls_dup"]),
        ("moved", ids["bridge_dup"]),
    ]
    row = _row(database, ids["decls_dup"])
    assert (row["state"], row["cancel_reason"], row["replaced_by"]) == (
        "cancelled",
        "duplicate",
        ids["decls"],
    )
    assert datetime.fromisoformat(row["cancelled_at"]).tzinfo is not None

    # No live item waits on a cancelled one: hydration is ready now, the
    # other two wait only on their live replacements.
    shown = invoke([*arguments, "work-graph", "show", "--project", PROJECT, "--json"])
    assert shown.exit_code == 0, shown.output
    graph = json.loads(shown.stdout)["graph"]
    assert ids["hydration"] in graph["ready"]
    records = cancellation_records(database, PROJECT)
    assert set(records) == {ids["sizers"], ids["decls_dup"], ids["bridge_dup"]}
    assert records[ids["bridge_dup"]].replaced_by == ids["bridge"]


def test_replaying_the_identical_cancellation_writes_nothing(state) -> None:
    arguments, database = state
    ids = _seed_pr2(database)
    args = ("--cancel-reason", "duplicate", "--replaced-by", ids["decls"])
    first = _set_state(arguments, ids["decls_dup"], *args, "--json")
    assert first.exit_code == 0, first.output
    events = len(_events(database))
    before = tuple(_row(database, ids["decls_dup"]))

    second = _set_state(arguments, ids["decls_dup"], *args, "--json")

    assert second.exit_code == 0, second.output
    assert json.loads(second.stdout)["released_prerequisites"] == {
        "moved": [],
        "removed": [],
        "unresolved": [],
    }
    assert len(_events(database)) == events
    assert tuple(_row(database, ids["decls_dup"])) == before


# --- replacement chains ---------------------------------------------------


def test_a_duplicate_chain_resolves_to_the_live_end(state) -> None:
    """A is a duplicate of B, B of C: A's dependant moves onto C."""

    arguments, database = state
    a = _node(database, "roadmap:chain-a", "1ALL-3201", "Chain A")
    b = _node(database, "roadmap:chain-b", "1ALL-3202", "Chain B")
    c = _node(database, "roadmap:chain-c", "1ALL-3203", "Chain C")
    d = _node(database, "roadmap:chain-d", "1ALL-3204", "Waits on A")
    _edge(database, a, d)
    first = _set_state(arguments, b, "--cancel-reason", "duplicate", "--replaced-by", c)
    assert first.exit_code == 0, first.output

    result = _set_state(
        arguments, a, "--cancel-reason", "duplicate", "--replaced-by", b, "--json"
    )

    assert result.exit_code == 0, result.output
    (moved,) = json.loads(result.stdout)["released_prerequisites"]["moved"]
    assert moved["replacement"] == c
    assert moved["note"] == f"via {b}"
    assert _prerequisites(database) == {(c, d)}


def test_a_dead_end_chain_is_unresolved_with_a_fix_that_works(state) -> None:
    """A is a duplicate of B, and B was cancelled with no successor: the
    link stays, the output prints the exact clearing command, and running
    that command frees A's dependant in the same transaction."""

    arguments, database = state
    a = _node(database, "roadmap:dead-a", "1ALL-3301", "Dead A")
    b = _node(database, "roadmap:dead-b", "1ALL-3302", "Dead B")
    c = _node(database, "roadmap:dead-c", "1ALL-3303", "Live C")
    d = _node(database, "roadmap:dead-d", "1ALL-3304", "Waits on A")
    _edge(database, a, d)
    assert _set_state(arguments, b, "--cancel-reason", "obsolete").exit_code == 0

    result = _set_state(
        arguments, a, "--cancel-reason", "duplicate", "--replaced-by", b
    )

    assert result.exit_code == 0, result.output
    fix = (
        f"harness work-graph set-state --project {PROJECT} --node-id {b} "
        "--state cancelled --cancel-reason superseded "
        "--replaced-by <live-node-id>"
    )
    assert (
        f"unresolved prerequisite {a} -> {d}: replacement {b} is cancelled "
        "with no replacement of its own"
    ) in result.stdout
    assert f"  fix: {fix}" in result.stdout
    assert _prerequisites(database) == {(a, d)}
    assert _events(database, "work_graph.cancelled_prerequisite_released") == []

    # The tick reports the same link, with the same fix, and writes nothing.
    events = len(_events(database))
    reconcile = invoke([*arguments, "work-graph", "reconcile", "--json"])
    assert reconcile.exit_code == 0, reconcile.output
    (repair,) = [
        r
        for r in json.loads(reconcile.stdout)
        if r.get("repair") == "cancelled_prerequisites"
    ]
    assert [link["fix"] for link in repair["unresolved"]] == [fix]
    assert len(_events(database)) == events

    fixed = _set_state(
        arguments,
        b,
        "--cancel-reason",
        "superseded",
        "--replaced-by",
        c,
        "--json",
    )
    assert fixed.exit_code == 0, fixed.output
    (moved,) = json.loads(fixed.stdout)["released_prerequisites"]["moved"]
    assert (moved["cancelled_node"], moved["replacement"]) == (a, c)
    assert _prerequisites(database) == {(c, d)}


def test_a_duplicate_with_no_replacement_stays_gated_and_unresolved(
    state,
) -> None:
    """Linear's duplicate relation is not fetched, so a duplicate named
    without a replacement cannot move its links. They stay -- the
    dependant remains gated -- and the output names the command that
    records the replacement."""

    arguments, database = state
    a = _node(database, "roadmap:nodup-a", "1ALL-3401", "Duplicate, unnamed")
    d = _node(database, "roadmap:nodup-d", "1ALL-3402", "Waits on it")
    _edge(database, a, d)

    result = _set_state(arguments, a, "--cancel-reason", "duplicate", "--json")

    assert result.exit_code == 0, result.output
    released = json.loads(result.stdout)["released_prerequisites"]
    assert released["removed"] == [] and released["moved"] == []
    (link,) = released["unresolved"]
    assert link["note"] == "no replacement recorded"
    assert link["fix"] == (
        f"harness work-graph set-state --project {PROJECT} --node-id {a} "
        "--state cancelled --cancel-reason duplicate "
        "--replaced-by <live-node-id>"
    )
    assert _prerequisites(database) == {(a, d)}
    assert _events(database, "work_graph.cancelled_prerequisite_released") == []


def test_a_move_that_would_make_a_cycle_is_left_with_a_remove_edge_fix(
    state,
) -> None:
    arguments, database = state
    a = _node(database, "roadmap:cyc-a", "1ALL-3501", "Cancelled A")
    c = _node(database, "roadmap:cyc-c", "1ALL-3502", "Replacement C")
    d = _node(database, "roadmap:cyc-d", "1ALL-3503", "Waits on A, gates C")
    _edge(database, a, d)
    _edge(database, d, c)

    result = _set_state(
        arguments, a, "--cancel-reason", "duplicate", "--replaced-by", c, "--json"
    )

    assert result.exit_code == 0, result.output
    (link,) = json.loads(result.stdout)["released_prerequisites"]["unresolved"]
    assert "cycle" in link["note"]
    assert link["fix"] == (
        f"harness work-graph remove-edge --project {PROJECT} --from {a} --to {d}"
    )
    assert _prerequisites(database) == {(a, d), (d, c)}


# --- legacy rows: the reconcile tick guesses from the old note ------------


def test_reconcile_releases_legacy_cancellations_from_their_note(state) -> None:
    """Rows cancelled before migration 0142 carry only ``parked_reason``.
    ``work-graph reconcile`` (``graph_lifecycle.tick``) infers the reason
    and a bare Linear replacement id from it, and a second run writes
    nothing."""

    arguments, database = state
    live = _node(database, "roadmap:legacy-live", "1ALL-3611", "The kept one")
    dup = _node(
        database,
        "roadmap:legacy-dup",
        "1ALL-3610",
        "The duplicate",
        state="cancelled",
        parked_reason="Duplicate of 1ALL-3611 (closed in Linear)",
    )
    dead = _node(
        database,
        "roadmap:legacy-obsolete",
        "1ALL-3620",
        "No longer needed",
        state="cancelled",
        parked_reason="dropped after the 2026-09-20 ruling",
    )
    # Legacy rows predate ``cancelled_at``.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE work_nodes SET cancelled_at = NULL WHERE node_id IN (?, ?)",
            (dup, dead),
        )
    waits_dup = _node(database, "roadmap:legacy-w1", "1ALL-3612", "Waits on dup")
    waits_dead = _node(database, "roadmap:legacy-w2", "1ALL-3621", "Waits on dead")
    _edge(database, dup, waits_dup)
    _edge(database, dead, waits_dead)
    records = cancellation_records(database, PROJECT)
    assert (records[dup].reason, records[dup].reason_recorded) == ("duplicate", False)
    assert records[dup].replaced_by == "1ALL-3611"
    assert records[dead].reason == "obsolete"
    # A legacy row has no cancelled_at: its updated_at stands in.
    assert records[dead].cancelled_at == _row(database, dead)["updated_at"]

    first = invoke([*arguments, "work-graph", "reconcile", "--json"])

    assert first.exit_code == 0, first.output
    (repair,) = [
        r
        for r in json.loads(first.stdout)
        if r.get("repair") == "cancelled_prerequisites"
    ]
    assert [(m["cancelled_node"], m["replacement"]) for m in repair["moved"]] == [
        (dup, live)
    ]
    assert [r["cancelled_node"] for r in repair["removed"]] == [dead]
    assert _prerequisites(database) == {(live, waits_dup)}

    edges = _prerequisites(database)
    second = invoke([*arguments, "work-graph", "reconcile", "--json"])
    assert second.exit_code == 0, second.output
    assert not [
        r
        for r in json.loads(second.stdout)
        if r.get("repair") == "cancelled_prerequisites"
    ]
    assert _prerequisites(database) == edges
    released = _events(database, "work_graph.cancelled_prerequisite_released")
    assert len(released) == 2


def test_tick_direct_releases_on_its_own_transaction(state) -> None:
    _, database = state
    a = _node(
        database,
        "roadmap:tick-a",
        "1ALL-3701",
        "Superseded",
        state="cancelled",
        parked_reason="superseded by roadmap:tick-b",
    )
    b = _node(database, "roadmap:tick-b", "1ALL-3702", "Ruling's replacement")
    d = _node(database, "roadmap:tick-d", "1ALL-3703", "Waits on A")
    _edge(database, a, d)

    results = tick(database, now=NOW)

    (repair,) = [r for r in results if r.get("repair") == "cancelled_prerequisites"]
    assert repair["moved"][0]["reason"] == "superseded"
    assert _prerequisites(database) == {(b, d)}


def _all_rows(database: Database, table: str) -> list[tuple]:
    return [
        tuple(row)
        for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid")
    ]


def _packet(database: Database, packet_id: str, issue_id: str, state: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
            "cell_id, session_id, generation, model_tier, effort, "
            "allowed_files_json, worktree, depends_on_json, red_test, "
            "verification_json, invariants, resource_note, state, created_at, "
            "updated_at) VALUES (?, ?, ?, 'cell-demo', 'session-demo', 1, "
            "'sonnet', 'medium', '[]', '/wt', '[]', 't', '[]', 'i', 'r', ?, ?, ?)",
            (
                packet_id,
                issue_id,
                PROJECT,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _admit(database: Database, issue_id: str, project_key: str = PROJECT) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, admitted_at, updated_at) VALUES (?, ?, 2, 'queued', ?, ?)",
            (issue_id, project_key, NOW.isoformat(), NOW.isoformat()),
        )


def test_tick_never_moves_a_link_onto_a_node_that_does_not_exist(state) -> None:
    """Old parked notes that only look like they name a replacement: a
    date, prose, a negated "duplicate", an issue id nobody admitted. The
    tick moves nothing onto a phantom ``issue:`` node; each link is
    either removed (the note infers obsolete) or left unresolved with
    the command that names a real replacement. A bare id that IS an
    admitted issue of the project still moves onto its ``issue:`` node.
    """

    _, database = state
    notes = {
        "dated": "superseded by 2026-09-20 ruling",
        "prose": "replaced by utf-8 plan",
        "negated": "not a duplicate, dropped",
        "unadmitted": "Duplicate of 1ALL-3152",
        "admitted": "Duplicate of 1ALL-3160 (closed in Linear)",
        "elsewhere": "Duplicate of 1ALL-3170",
    }
    _admit(database, "1ALL-3160")
    _admit(database, "1ALL-3170", project_key="other")
    cancelled: dict[str, str] = {}
    waits: dict[str, str] = {}
    for number, (key, note) in enumerate(notes.items()):
        cancelled[key] = _node(
            database,
            f"roadmap:phantom-{key}",
            f"1ALL-38{number}0",
            f"Cancelled ({key})",
            state="cancelled",
            parked_reason=note,
        )
        waits[key] = _node(
            database,
            f"roadmap:phantom-{key}-w",
            f"1ALL-38{number}1",
            f"Waits on {key}",
        )
        _edge(database, cancelled[key], waits[key])

    results = tick(database, now=NOW)

    (repair,) = [r for r in results if r.get("repair") == "cancelled_prerequisites"]
    assert [(m["cancelled_node"], m["replacement"]) for m in repair["moved"]] == [
        (cancelled["admitted"], "issue:1ALL-3160")
    ]
    # The move target is a LIVE admitted issue of this project, not a
    # node the graph would project as cancelled.
    assert tuple(
        database.execute(
            "SELECT project_key, state FROM admitted_issues WHERE issue_id = ?",
            ("1ALL-3160",),
        ).fetchone()
    ) == (PROJECT, "queued")
    assert [r["cancelled_node"] for r in repair["removed"]] == [cancelled["negated"]]
    assert repair["removed"][0]["reason"] == "obsolete"
    unresolved = {link["cancelled_node"]: link for link in repair["unresolved"]}
    assert set(unresolved) == {
        cancelled["dated"],
        cancelled["prose"],
        cancelled["unadmitted"],
        cancelled["elsewhere"],
    }
    assert unresolved[cancelled["dated"]]["note"] == "no replacement recorded"
    assert unresolved[cancelled["prose"]]["note"] == "no replacement recorded"
    assert unresolved[cancelled["unadmitted"]]["note"] == (
        "replacement 1ALL-3152 is not a known node"
    )
    assert unresolved[cancelled["elsewhere"]]["note"] == (
        "replacement 1ALL-3170 is not a known node"
    )
    for key in ("dated", "prose"):
        assert unresolved[cancelled[key]]["fix"] == (
            f"harness work-graph set-state --project {PROJECT} "
            f"--node-id {cancelled[key]} --state cancelled "
            "--cancel-reason superseded --replaced-by <live-node-id>"
        )
    assert unresolved[cancelled["unadmitted"]]["fix"] == (
        f"harness work-graph set-state --project {PROJECT} "
        f"--node-id {cancelled['unadmitted']} --state cancelled "
        "--cancel-reason duplicate --replaced-by <live-node-id>"
    )
    edges = _prerequisites(database)
    assert not [edge for edge in edges if edge[0].startswith("issue:2026")]
    assert edges == {
        ("issue:1ALL-3160", waits["admitted"]),
        *(
            (cancelled[key], waits[key])
            for key in ("dated", "prose", "unadmitted", "elsewhere")
        ),
    }

    events = len(_events(database))
    assert tick(database, now=NOW)
    assert len(_events(database)) == events


@pytest.mark.parametrize(
    ("packet_state", "issue_state", "why"),
    [
        ("rejected", "in_development", "is rejected"),
        ("failed", "in_development", "is failed"),
        ("planned", "done", "is obsolete: issue 1ALL-3191 is done"),
    ],
)
def test_a_replacement_that_projects_cancelled_leaves_the_link_reported(
    state, packet_state, issue_state, why
) -> None:
    """A duplicate whose replacement is a derived node the graph projects
    as ``cancelled`` (a failed/rejected packet, or unstarted work on a
    done issue): set-state accepts the named packet (it exists in the
    project), but neither set-state nor the lifecycle tick moves the
    dependant's link onto it -- the link stays in place and is reported
    unresolved with the set-state command that clears it."""

    arguments, database = state
    _admit(database, "1ALL-3191")
    database.execute(
        "UPDATE admitted_issues SET state = ? WHERE issue_id = ?",
        (issue_state, "1ALL-3191"),
    )
    _packet(database, "pkt-609-dead", "1ALL-3191", packet_state)
    dup = _node(database, "roadmap:dead-dup", "1ALL-3192", "Duplicate")
    waits = _node(database, "roadmap:dead-waits", "1ALL-3193", "Waits")
    _edge(database, dup, waits)
    fix = (
        f"harness work-graph set-state --project {PROJECT} "
        f"--node-id {dup} --state cancelled "
        "--cancel-reason duplicate --replaced-by <live-node-id>"
    )

    result = _set_state(
        arguments,
        dup,
        "--cancel-reason",
        "duplicate",
        "--replaced-by",
        "packet:pkt-609-dead",
        "--json",
    )
    assert result.exit_code == 0, result.output
    released = json.loads(result.stdout)["released_prerequisites"]
    assert released["moved"] == [] and released["removed"] == []
    (link,) = released["unresolved"]
    assert link["note"] == (
        f"replacement packet packet:pkt-609-dead {why} (cancelled)"
    )
    assert link["fix"] == fix
    events = len(_events(database))

    results = tick(database, now=NOW)

    (repair,) = [r for r in results if r.get("repair") == "cancelled_prerequisites"]
    assert repair["moved"] == [] and repair["removed"] == []
    (link,) = repair["unresolved"]
    assert (link["cancelled_node"], link["dependant"], link["fix"]) == (
        dup,
        waits,
        fix,
    )
    assert _prerequisites(database) == {(dup, waits)}
    assert _events(database, "work_graph.cancelled_prerequisite_released") == []
    assert len(_events(database)) == events


# --- import and upsert-edge never re-add a released link -----------------


def _import(arguments: list[str], tmp_path: Path, document: dict):
    path = tmp_path / "roadmap.json"
    path.write_text(json.dumps(document))
    return invoke(
        [
            *arguments,
            "work-graph",
            "import",
            "--project",
            PROJECT,
            "--file",
            str(path),
            "--json",
        ]
    )


def test_import_skips_a_released_link_so_the_tick_settles(
    state, tmp_path: Path
) -> None:
    arguments, database = state
    document = {
        "project_key": PROJECT,
        "nodes": [
            {
                "node_id": "roadmap:imp-a",
                "title": "Superseded",
                "issue_id": "1ALL-3901",
            },
            {
                "node_id": "roadmap:imp-b",
                "title": "Its replacement",
                "issue_id": "1ALL-3902",
            },
            {
                "node_id": "roadmap:imp-d",
                "title": "Waits on A",
                "issue_id": "1ALL-3903",
            },
        ],
        "edges": [{"from": "roadmap:imp-a", "to": "roadmap:imp-d"}],
    }
    first = _import(arguments, tmp_path, document)
    assert first.exit_code == 0, first.output
    cancel = _set_state(
        arguments,
        "roadmap:imp-a",
        "--cancel-reason",
        "superseded",
        "--replaced-by",
        "roadmap:imp-b",
    )
    assert cancel.exit_code == 0, cancel.output
    assert _prerequisites(database) == {("roadmap:imp-b", "roadmap:imp-d")}
    # The plan document still says A -> D, and A stays cancelled.
    document["nodes"][0]["state"] = "cancelled"
    events = len(_events(database))

    replay = _import(arguments, tmp_path, document)

    assert replay.exit_code == 0, replay.output
    report = json.loads(replay.stdout)
    assert report["skipped_cancelled"] == ["roadmap:imp-a->roadmap:imp-d"]
    assert report["edges_upserted"] == []
    assert _prerequisites(database) == {("roadmap:imp-b", "roadmap:imp-d")}
    after_import = len(_events(database))
    tick(database, now=NOW)
    tick(database, now=NOW)
    released = _events(database, "work_graph.cancelled_prerequisite_released")
    assert len(released) == 1
    assert len(_events(database)) == after_import
    assert after_import - events <= 1  # at most the node's own upsert event


def test_upsert_edge_from_a_cancelled_node_refuses_with_zero_writes(
    state,
) -> None:
    arguments, database = state
    a = _node(database, "roadmap:ue-a", "1ALL-3951", "Obsolete")
    d = _node(database, "roadmap:ue-d", "1ALL-3952", "Live")
    assert _set_state(arguments, a, "--cancel-reason", "obsolete").exit_code == 0
    events = len(_events(database))

    result = invoke(
        [
            *arguments,
            "work-graph",
            "upsert-edge",
            "--project",
            PROJECT,
            "--from",
            a,
            "--to",
            d,
        ]
    )

    assert result.exit_code == 2
    assert f"{a} is cancelled, so it gates nothing" in result.stderr
    assert (
        f"harness work-graph set-state --project {PROJECT} --node-id {a} "
        "--state planned"
    ) in result.stderr
    assert _prerequisites(database) == set()
    assert len(_events(database)) == events


# --- competing mutation ---------------------------------------------------


def test_two_connections_cancelling_the_same_node_one_wins(
    configured_repo: tuple[Path, Path],
) -> None:
    """Two writers (the auto-admit/plan-reconcile compare-and-set shape,
    ``expected_state='planned'``) race on separate connections: exactly
    one cancels and releases, the other refuses with no write."""

    _, state_dir = configured_repo
    state_dir.mkdir(parents=True, exist_ok=True)
    first_db = Database.open(state_dir / "state.db")
    try:
        ids = _seed_pr2(first_db)
        barrier = threading.Barrier(2)
        outcomes: list[object] = []

        def cancel() -> None:
            # Each writer owns its own connection, opened on its thread.
            database = Database.open(state_dir / "state.db")
            try:
                barrier.wait()
                outcomes.append(
                    _store(database).set_state(
                        ids["decls_dup"],
                        "cancelled",
                        expected_state="planned",
                        cancel_reason="duplicate",
                        replaced_by=ids["decls"],
                    )
                )
            except ValueError as error:
                outcomes.append(error)
            finally:
                database.close()

        threads = [threading.Thread(target=cancel) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        refusals = [o for o in outcomes if isinstance(o, ValueError)]
        wins = [o for o in outcomes if not isinstance(o, ValueError)]
        assert len(wins) == 1 and len(refusals) == 1, outcomes
        assert "is no longer 'planned'" in str(refusals[0])
        assert len(wins[0].moved) == 1
        assert len(_events(first_db, "work_graph.cancelled_prerequisite_released")) == 1
        assert len(_events(first_db, "work_graph.node_state")) == 1
        assert (ids["decls"], ids["fleet"]) in _prerequisites(first_db)
    finally:
        first_db.close()


# --- typed refusals: exit 2, zero writes ----------------------------------


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (
            ("--cancel-reason", "obsolete", "--replaced-by", "roadmap:ref-live"),
            "a replacement needs cancel reason 'duplicate' or 'superseded'",
        ),
        (
            ("--cancel-reason", "duplicate", "--replaced-by", "roadmap:ref-ghost"),
            "unknown replacement 'roadmap:ref-ghost' in project 'demo'",
        ),
        (
            ("--cancel-reason", "duplicate", "--replaced-by", "issue:NOPE-1"),
            "unknown replacement 'issue:NOPE-1' in project 'demo'",
        ),
        (
            ("--cancel-reason", "duplicate", "--replaced-by", "roadmap:ref-foreign"),
            "unknown replacement 'roadmap:ref-foreign' in project 'demo'",
        ),
        (
            ("--cancel-reason", "superseded", "--replaced-by", "issue:1ALL-3870"),
            "unknown replacement 'issue:1ALL-3870' in project 'demo'",
        ),
        (
            ("--cancel-reason", "duplicate", "--replaced-by", "packet:pkt-ghost"),
            "unknown replacement 'packet:pkt-ghost' in project 'demo'",
        ),
        (
            ("--cancel-reason", "duplicate", "--replaced-by", "roadmap:ref-a"),
            "cannot replace itself",
        ),
        (
            ("--cancel-reason", "duplicate", "--replaced-by", "not a node id"),
            "replaced_by",
        ),
    ],
)
def test_cancellation_refusals_write_nothing(state, extra, message) -> None:
    """Every replacement form resolves inside the node's own project
    (the resolver the release follows): an unknown roadmap node, an
    issue nobody admitted, another project's roadmap node or admitted
    issue, and an unknown packet are all refused with zero writes."""

    arguments, database = state
    a = _node(database, "roadmap:ref-a", "1ALL-3801", "Refused")
    _node(database, "roadmap:ref-live", "1ALL-3802", "Live")
    d = _node(database, "roadmap:ref-d", "1ALL-3803", "Waits")
    _store(database).upsert_node(
        node_id="roadmap:ref-foreign",
        project_key="other",
        title="Another project's task",
        issue_id="1ALL-3860",
    )
    _admit(database, "1ALL-3870", project_key="other")
    _edge(database, a, d)
    events = len(_events(database))
    nodes = _all_rows(database, "work_nodes")
    edges = _all_rows(database, "work_edges")

    result = _set_state(arguments, a, *extra)

    assert result.exit_code == 2
    assert message in result.stderr
    assert len(_events(database)) == events
    assert _all_rows(database, "work_nodes") == nodes
    assert _all_rows(database, "work_edges") == edges


def test_a_cancel_reason_on_a_live_state_is_refused(state) -> None:
    arguments, database = state
    a = _node(database, "roadmap:ref-live-state", "1ALL-3901", "Live")
    events = len(_events(database))

    result = invoke(
        [
            *arguments,
            "work-graph",
            "set-state",
            "--project",
            PROJECT,
            "--node-id",
            a,
            "--state",
            "blocked",
            "--cancel-reason",
            "obsolete",
        ]
    )

    assert result.exit_code == 2
    assert "only applies to state 'cancelled'" in result.stderr
    assert len(_events(database)) == events


def test_an_unknown_cancel_reason_is_an_argparse_refusal(state) -> None:
    arguments, database = state
    a = _node(database, "roadmap:ref-choice", "1ALL-3902", "Live")
    result = _set_state(arguments, a, "--cancel-reason", "abandoned")
    assert result.exit_code == 2
    assert _row(database, a)["state"] == "planned"


# --- leaving cancelled clears the record ----------------------------------


def test_reopening_clears_the_cancellation_record(state) -> None:
    arguments, database = state
    a = _node(database, "roadmap:reopen-a", "1ALL-4001", "Reopened")
    b = _node(database, "roadmap:reopen-b", "1ALL-4002", "Replacement")
    assert (
        _set_state(
            arguments, a, "--cancel-reason", "superseded", "--replaced-by", b
        ).exit_code
        == 0
    )
    _store(database).set_state(a, "planned")
    row = _row(database, a)
    assert (row["cancel_reason"], row["replaced_by"], row["cancelled_at"]) == (
        None,
        None,
        None,
    )

    assert _set_state(arguments, a, "--cancel-reason", "obsolete").exit_code == 0
    # An import/upsert that moves the node back out clears it too.
    _node(database, a, "1ALL-4001", "Reopened", state="planned")
    row = _row(database, a)
    assert (row["cancel_reason"], row["cancelled_at"]) == (None, None)


def test_reopening_names_the_released_links_without_restoring_them(
    state,
) -> None:
    arguments, database = state
    a = _node(database, "roadmap:rg-a", "1ALL-4011", "Cancelled then reopened")
    b = _node(database, "roadmap:rg-b", "1ALL-4012", "Its replacement")
    d = _node(database, "roadmap:rg-d", "1ALL-4013", "Waited on A")
    e = _node(database, "roadmap:rg-e", "1ALL-4014", "Also waited on A")
    _edge(database, a, d)
    _edge(database, a, e)
    assert (
        _set_state(
            arguments, a, "--cancel-reason", "superseded", "--replaced-by", b
        ).exit_code
        == 0
    )
    event_ids = [
        str(row["event_id"])
        for row in database.execute(
            "SELECT event_id FROM events WHERE event_type = "
            "'work_graph.cancelled_prerequisite_released' ORDER BY sequence"
        ).fetchall()
    ]
    assert len(event_ids) == 2
    edges = _prerequisites(database)

    reopened = invoke(
        [
            *arguments,
            "work-graph",
            "set-state",
            "--project",
            PROJECT,
            "--node-id",
            a,
            "--state",
            "planned",
        ]
    )

    assert reopened.exit_code == 0, reopened.output
    assert _prerequisites(database) == edges  # never restored automatically
    assert "work_graph.cancelled_prerequisite_released events" in reopened.stdout
    for event_id in event_ids:
        assert event_id in reopened.stdout
    for dependant in (d, e):
        assert (
            f"harness work-graph upsert-edge --project {PROJECT} "
            f"--from {a} --to {dependant}  (it was moved onto {b})"
        ) in reopened.stdout

    # Restoring one link drops it from the guidance; a later move out of
    # a live state prints none.
    restore = invoke(
        [
            *arguments,
            "work-graph",
            "upsert-edge",
            "--project",
            PROJECT,
            "--from",
            a,
            "--to",
            d,
        ]
    )
    assert restore.exit_code == 0, restore.output
    again = invoke(
        [
            *arguments,
            "work-graph",
            "set-state",
            "--project",
            PROJECT,
            "--node-id",
            a,
            "--state",
            "blocked",
            "--json",
        ]
    )
    assert again.exit_code == 0, again.output
    assert "reopen_guidance" not in json.loads(again.stdout)


def test_upserts_into_cancelled_stamp_cancelled_at_once(
    state,
) -> None:
    _, database = state
    a = _node(
        database,
        "roadmap:stamp-a",
        "1ALL-4021",
        "Imported cancelled",
        state="cancelled",
    )
    stamped = _row(database, a)["cancelled_at"]
    assert stamped == NOW.isoformat()
    # A later upsert that keeps it cancelled keeps the first stamp.
    later = WorkGraphStore(
        database,
        events=EventStore(database),
        now=lambda: NOW.replace(hour=11),
    )
    later.upsert_node(
        node_id=a,
        project_key=PROJECT,
        title="Retitled",
        issue_id="1ALL-4021",
        state="cancelled",
    )
    assert _row(database, a)["cancelled_at"] == stamped
    # A planned node an upsert moves into cancelled is stamped then.
    b = _node(database, "roadmap:stamp-b", "1ALL-4022", "Planned first")
    assert _row(database, b)["cancelled_at"] is None
    later.upsert_node(
        node_id=b,
        project_key=PROJECT,
        title="Planned first",
        issue_id="1ALL-4022",
        state="cancelled",
    )
    assert _row(database, b)["cancelled_at"] == NOW.replace(hour=11).isoformat()


def test_the_migration_constrains_cancel_reason(state) -> None:
    _, database = state
    _node(database, "roadmap:mig-a", "1ALL-4101", "Constrained")
    with (
        pytest.raises(sqlite3.IntegrityError),
        database.transaction() as connection,
    ):
        connection.execute(
            "UPDATE work_nodes SET cancel_reason = 'abandoned' "
            "WHERE node_id = 'roadmap:mig-a'"
        )


# --- linear-reconcile --apply records the reason ---------------------------


def test_linear_reconcile_apply_records_duplicate_and_releases(
    configured_repo_with_linear: tuple[Path, Path],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, state_dir = configured_repo_with_linear
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        dup = _node(database, "roadmap:lin-dup", "ENG-41", "Duplicate in Linear")
        gone = _node(database, "roadmap:lin-gone", "ENG-42", "Canceled in Linear")
        d1 = _node(database, "roadmap:lin-d1", "ENG-43", "Waits on dup")
        d2 = _node(database, "roadmap:lin-d2", "ENG-44", "Waits on gone")
        _edge(database, dup, d1)
        _edge(database, gone, d2)
        _wire_linear(
            monkeypatch,
            FakeLinearReader(
                issues={
                    "ENG-41": FakeIssue("ENG-41", "Duplicate"),
                    "ENG-42": FakeIssue("ENG-42", "Canceled"),
                    "ENG-43": FakeIssue("ENG-43", "Todo"),
                    "ENG-44": FakeIssue("ENG-44", "Todo"),
                },
                open_issues=[
                    FakeIssue("ENG-43", "Todo"),
                    FakeIssue("ENG-44", "Todo"),
                ],
            ),
        )

        result = invoke(
            [
                *base_arguments(configured_repo_with_linear),
                "work-graph",
                "linear-reconcile",
                "--project",
                PROJECT,
                "--apply",
                "--json",
            ]
        )

        assert result.exit_code == 0, result.output
        released = {
            item["node_id"]: item
            for item in json.loads(result.stdout)["apply"]["released_prerequisites"]
        }
        # Linear names no replacement: the duplicate's dependant stays
        # gated, reported with the command that names one.
        (unresolved,) = released[dup]["unresolved"]
        assert unresolved["reason"] == "duplicate"
        assert "--replaced-by <live-node-id>" in unresolved["fix"]
        assert released[gone]["removed"][0]["reason"] == "obsolete"
        assert _row(database, dup)["cancel_reason"] == "duplicate"
        assert _row(database, gone)["cancel_reason"] == "obsolete"
        assert _prerequisites(database) == {(dup, d1)}
    finally:
        database.close()


def test_linear_reconcile_apply_moves_a_duplicate_onto_its_linear_target(
    configured_repo_with_linear: tuple[Path, Path],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-609 correction c6ba8c7a packet 2: ``linear-reconcile``
    reads each Duplicate's Linear duplicate relation and resolves it in
    the project (a roadmap node bound to the target, else its admitted
    ``issue:`` node); ``--apply`` records it as ``replaced_by`` and the
    same set_state moves the dependant's link onto it. A target this
    project does not hold keeps the link gated and reported."""

    _, state_dir = configured_repo_with_linear
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        canon = _node(database, "roadmap:lin-canon", "ENG-60", "Canonical")
        dup = _node(database, "roadmap:lin-dup-a", "ENG-61", "Dup of a node")
        dup_issue = _node(database, "roadmap:lin-dup-b", "ENG-62", "Dup of issue")
        stray = _node(database, "roadmap:lin-dup-c", "ENG-63", "Dup elsewhere")
        d1 = _node(database, "roadmap:lin-w1", "ENG-64", "Waits on a")
        d2 = _node(database, "roadmap:lin-w2", "ENG-65", "Waits on b")
        d3 = _node(database, "roadmap:lin-w3", "ENG-66", "Waits on c")
        _admit(database, "ENG-70")
        _edge(database, dup, d1)
        _edge(database, dup_issue, d2)
        _edge(database, stray, d3)
        todo = [
            FakeIssue(issue_id, "Todo")
            for issue_id in ("ENG-60", "ENG-64", "ENG-65", "ENG-66")
        ]
        _wire_linear(
            monkeypatch,
            FakeLinearReader(
                issues={
                    "ENG-61": FakeIssue("ENG-61", "Duplicate", duplicate_of="ENG-60"),
                    "ENG-62": FakeIssue("ENG-62", "Duplicate", duplicate_of="ENG-70"),
                    "ENG-63": FakeIssue("ENG-63", "Duplicate", duplicate_of="ZZ-9"),
                    **{issue.issue_id: issue for issue in todo},
                },
                open_issues=todo,
            ),
        )
        command = [
            *base_arguments(configured_repo_with_linear),
            "work-graph",
            "linear-reconcile",
            "--project",
            PROJECT,
            "--json",
        ]

        dry = invoke(command)
        assert dry.exit_code == 0, dry.output
        closable = json.loads(dry.stdout)["closable"]["items"]
        steps = {s["node_id"]: s for s in closable}
        assert (steps[dup]["duplicate_of"], steps[dup]["replaced_by"]) == (
            "ENG-60",
            canon,
        )
        assert steps[dup_issue]["replaced_by"] == "issue:ENG-70"
        assert (steps[stray]["duplicate_of"], steps[stray]["replaced_by"]) == (
            "ZZ-9",
            None,
        )
        assert _prerequisites(database) == {(dup, d1), (dup_issue, d2), (stray, d3)}

        result = invoke([*command, "--apply"])

        assert result.exit_code == 0, result.output
        released = {
            item["node_id"]: item
            for item in json.loads(result.stdout)["apply"]["released_prerequisites"]
        }
        (moved,) = released[dup]["moved"]
        assert (moved["dependant"], moved["replacement"]) == (d1, canon)
        (moved,) = released[dup_issue]["moved"]
        assert moved["replacement"] == "issue:ENG-70"
        (unresolved,) = released[stray]["unresolved"]
        assert unresolved["fix"] == (
            f"harness work-graph set-state --project {PROJECT} "
            f"--node-id {stray} --state cancelled "
            "--cancel-reason duplicate --replaced-by <live-node-id>"
        )
        for node_id, replaced_by in (
            (dup, canon),
            (dup_issue, "issue:ENG-70"),
            (stray, None),
        ):
            row = _row(database, node_id)
            assert (row["state"], row["cancel_reason"], row["replaced_by"]) == (
                "cancelled",
                "duplicate",
                replaced_by,
            )
        assert _prerequisites(database) == {
            (canon, d1),
            ("issue:ENG-70", d2),
            (stray, d3),
        }
    finally:
        database.close()
