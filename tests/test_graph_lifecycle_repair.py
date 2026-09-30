"""INFRA-336 adversarial regressions for constant-cost repair marking
(finding 3) and evidence-honest completion causation (finding 4).

``EventStore.append`` must do exactly one O(1) write to mark bound graph
scope repairable, regardless of how many nodes are bound -- never a scan
or fan-out over ``work_node_bindings``. ``graph_lifecycle.tick`` is the
sole place bindings are walked, in batches bounded by ``limit``, driven
by comparing each binding's own ``checked_sequence`` against the durable
``work_graph_repair.event_watermark``. A completion's journaled
causation must be the exact evidence event that proved the bound
condition, never an unrelated later event that merely happened to
trigger the check.
"""

from __future__ import annotations

import json
from datetime import timedelta

from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.graph_lifecycle import reconcile_in, scope_hash, tick
from tests.test_graph_lifecycle import NOW, PROJECT, database, merge, seed  # noqa: F401

_WORK_NODE_SCHEMA_VERSION = 1


def _seed_bulk_bindings(
    db,
    count: int,
    *,
    prefix: str = "n",
    policy: str = "manual",
    emit_events: bool = True,
) -> list[str]:
    """Directly seed ``count`` bound roadmap nodes, bypassing ``bind_node``'s
    admitted-issue validation -- these tests exercise internal repair
    mechanics, not binding admission. ``prefix`` keeps node_ids from
    colliding across multiple calls against the same database. Zero-padded
    indices sort lexicographically in the same order as numerically, so
    node_id order is deterministic and predictable for cursor-rotation
    assertions."""

    node_ids = [f"roadmap:{prefix}-{i:04d}" for i in range(count)]
    events = EventStore(db)
    with db.transaction() as connection:
        for node_id in node_ids:
            connection.execute(
                "INSERT INTO work_nodes(node_id, schema_version, project_key, "
                "kind, issue_id, title, deliverable, authorized, optional, "
                "state, owner_role, claims_json, parked_reason, created_at, "
                "updated_at) VALUES (?, ?, ?, 'roadmap', NULL, ?, NULL, 1, 0, "
                "'planned', NULL, '[]', NULL, ?, ?)",
                (
                    node_id,
                    _WORK_NODE_SCHEMA_VERSION,
                    PROJECT,
                    node_id,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
            row = connection.execute(
                "SELECT * FROM work_nodes WHERE node_id=?", (node_id,)
            ).fetchone()
            connection.execute(
                "INSERT INTO work_node_bindings(node_id, execution_node, "
                "completion_json, revision, updated_at, scope_hash, "
                "checked_sequence) VALUES (?, ?, ?, 1, ?, ?, 0)",
                (
                    node_id,
                    f"issue:{node_id}",
                    json.dumps({"kind": policy}, sort_keys=True, separators=(",", ":")),
                    NOW.isoformat(),
                    scope_hash(row),
                ),
            )
            if emit_events:
                events.append(
                    connection,
                    EventInput(
                        event_type="work_graph.node_upserted",
                        aggregate_type="work_node",
                        aggregate_id=node_id,
                        payload={},
                    ),
                )
    return node_ids


def _watermark(db) -> int:
    row = db.execute(
        "SELECT event_watermark FROM work_graph_repair WHERE singleton=1"
    ).fetchone()
    return int(row["event_watermark"]) if row is not None else 0


def _sweep_cursor(db) -> str:
    row = db.execute(
        "SELECT sweep_cursor FROM work_graph_repair WHERE singleton=1"
    ).fetchone()
    return str(row["sweep_cursor"]) if row is not None else ""


def _checked_at_or_past(db, watermark: int) -> set[str]:
    return {
        row["node_id"]
        for row in db.execute(
            "SELECT node_id FROM work_node_bindings WHERE checked_sequence>=?",
            (watermark,),
        ).fetchall()
    }


# --- Finding 3: constant producer cost ---------------------------------


def test_append_cost_is_constant_in_the_number_of_bindings(database):  # noqa: F811
    _seed_bulk_bindings(database, 1, prefix="solo", emit_events=False)
    events = EventStore(database)

    watermark_before_small = _watermark(database)
    statements: list[str] = []
    database._connection.set_trace_callback(statements.append)
    try:
        with database.transaction() as connection:
            record_small = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="ENG-solo",
                    payload={},
                ),
            )
    finally:
        database._connection.set_trace_callback(None)
    small_statement_count = len(statements)
    assert not any("work_node_bindings" in s for s in statements)
    # The watermark advanced by exactly this one event.
    assert _watermark(database) == watermark_before_small + 1 == record_small.sequence

    _seed_bulk_bindings(database, 200, prefix="crowd", emit_events=False)
    watermark_before_large = _watermark(database)
    statements = []
    database._connection.set_trace_callback(statements.append)
    try:
        with database.transaction() as connection:
            record_large = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="ENG-crowd",
                    payload={},
                ),
            )
    finally:
        database._connection.set_trace_callback(None)
    large_statement_count = len(statements)

    # The write cost of one append does not grow with the number of bound
    # nodes: the only durable effect beyond the event row itself is one
    # O(1) watermark upsert, never a per-binding fan-out.
    assert not any("work_node_bindings" in s for s in statements)
    assert large_statement_count == small_statement_count
    # The watermark advanced by exactly this one event here too, even
    # with 201 bindings now present versus 1 -- the cost and the effect
    # of ``append`` do not grow with the number of bound nodes.
    assert _watermark(database) == watermark_before_large + 1 == record_large.sequence


# --- Finding 3: bounded, watermark-driven consumer tick -----------------


def test_tick_processes_at_most_limit_and_settled_bindings_stay_quiet(database):  # noqa: F811
    node_ids = _seed_bulk_bindings(database, 200, prefix="bounded")
    watermark = _watermark(database)
    assert watermark == len(node_ids)  # one event per seeded binding

    # All ticks below stay well inside the 60-second sweep window (after
    # the very first, which is always due on a never-repaired database),
    # so batches beyond the first are driven purely by the watermark
    # comparison, not by the periodic sweep's own rotation.
    first_batch = tick(database, now=NOW, limit=64)
    checked_after_first = _checked_at_or_past(database, watermark)
    assert len(checked_after_first) == 64
    assert first_batch == []  # manual policy: nothing ever drifts

    second_batch = tick(database, now=NOW + timedelta(seconds=1), limit=64)
    checked_after_second = _checked_at_or_past(database, watermark)
    assert len(checked_after_second) == 128
    assert checked_after_first < checked_after_second
    assert second_batch == []

    # Drain the rest (200 total, 64 processed so far leaves 136 -> 3 more
    # bounded batches at most).
    for offset in (2, 3, 4):
        tick(database, now=NOW + timedelta(seconds=offset), limit=64)
    fully_checked = _checked_at_or_past(database, watermark)
    assert fully_checked == set(node_ids)

    # A binding checked at the current watermark is not reconsidered
    # until a later event moves the watermark past it again: once every
    # binding is caught up, ticking repeatedly with no new event returns
    # nothing further and grows nothing further.
    for offset in (5, 6, 7):
        result = tick(database, now=NOW + timedelta(seconds=offset), limit=64)
        assert result == []
    assert _checked_at_or_past(database, watermark) == fully_checked


# --- Coordinator finding: the periodic sweep must rotate on a quiet ledger


def test_quiet_periodic_sweep_rotates_through_every_binding_and_repeats(
    database,  # noqa: F811
):
    """200 bindings, none ever completing (manual policy), and no new
    event after seeding: the watermark never advances, so the ordinary
    watermark-driven path does nothing past the first pass. Only the
    60-second periodic sweep can make further progress, and it must
    still reach every binding -- not get stuck reprocessing the same
    low-node_id batch forever because every processed binding collapses
    back to the same ``checked_sequence`` on a quiet ledger."""

    node_ids = sorted(_seed_bulk_bindings(database, 200, prefix="rotate"))
    watermark = _watermark(database)

    moment = NOW
    results = []
    for _ in range(4):
        results.append(tick(database, now=moment, limit=64))
        moment = moment + timedelta(seconds=61)  # always due: >=60s apart
    assert all(batch == [] for batch in results)  # nothing ever completes

    checked = _checked_at_or_past(database, watermark)
    assert checked == set(node_ids)

    # Exact rotation math (200 bindings, limit 64, zero-padded so
    # lexicographic order matches numeric order):
    #   tick1: indices   0.. 63  -> cursor lands on index  63
    #   tick2: indices  64..127  -> cursor lands on index 127
    #   tick3: indices 128..191  -> cursor lands on index 191
    #   tick4: indices 192..199 (8 left) + wraps to 0..55 -> cursor on 55
    assert _sweep_cursor(database) == node_ids[55]

    # The cycle then repeats: the fifth sweep (again >=60s later)
    # continues from index 55, landing back on ground the very first
    # sweep already covered (indices 56..63 overlap tick1's batch)
    # instead of erroring or stalling once every binding has been seen.
    fifth = tick(database, now=moment, limit=64)
    assert fifth == []
    assert _sweep_cursor(database) == node_ids[119]  # 56..119


# --- Finding 4: honest, evidence-derived causation -----------------------


def test_causation_is_the_review_merge_event_not_a_later_unrelated_one(database):  # noqa: F811
    seed(database, policy="review_merged")
    merge(database)
    evidence_sequence = database.execute(
        "SELECT sequence FROM events WHERE event_type='review.merged'"
    ).fetchone()[0]

    events = EventStore(database)
    with database.transaction() as connection:
        for i in range(5):
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id=f"UNRELATED-{i}",
                    payload={},
                ),
            )
    last_unrelated_sequence = database.execute(
        "SELECT COALESCE(MAX(sequence), 0) FROM events"
    ).fetchone()[0]
    assert last_unrelated_sequence > evidence_sequence

    results = tick(database, now=NOW)
    assert len(results) == 1
    payload = json.loads(
        database.execute(
            "SELECT payload_json FROM events WHERE event_type='work_graph.reconciled'"
        ).fetchone()[0]
    )
    assert payload["causation"] == "evidence"
    assert payload["evidence_sequence"] == evidence_sequence
    assert payload["observed_watermark"] >= evidence_sequence
    # The unrelated events that merely happened to run after the merge
    # are never claimed as the cause.
    assert payload["evidence_sequence"] != last_unrelated_sequence

    # A caller-supplied trigger is journaled purely as observation
    # context, clearly separate from the evidence that proves causation.
    with database.transaction() as connection:
        reconcile_in(
            connection,
            node_id="roadmap:slice",
            trigger_sequence=last_unrelated_sequence,
            now=NOW,
        )
    # Already done: replaying finds no drift and appends nothing new, so
    # the trigger-labelled call above adds no second reconciled event.
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='work_graph.reconciled'"
        ).fetchone()[0]
        == 1
    )

    # Exercise the trigger label directly against a fresh binding so it
    # is provably distinct from evidence_sequence.
    seed(database, policy="review_merged", node="roadmap:second")
    merge_events_before = database.execute(
        "SELECT COUNT(*) FROM events WHERE event_type='review.merged'"
    ).fetchone()[0]
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state='merged', merge_sha='merge-1' "
            "WHERE review_id='review-1'"
        )
        events.append(
            connection,
            EventInput(
                event_type="review.merged",
                aggregate_type="review",
                aggregate_id="review-1",
                payload={},
            ),
        )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='review.merged'"
        ).fetchone()[0]
        == merge_events_before + 1
    )
    second_evidence_sequence = database.execute(
        "SELECT MAX(sequence) FROM events WHERE event_type='review.merged'"
    ).fetchone()[0]
    with database.transaction() as connection:
        outcome = reconcile_in(
            connection,
            node_id="roadmap:second",
            trigger_sequence=999999,
            now=NOW,
        )
    assert len(outcome) == 1
    second_payload = json.loads(
        database.execute(
            "SELECT payload_json FROM events WHERE event_type='work_graph.reconciled' "
            "AND aggregate_id='roadmap:second'"
        ).fetchone()[0]
    )
    assert second_payload["evidence_sequence"] == second_evidence_sequence
    assert second_payload["trigger_sequence"] == 999999
    assert second_payload["trigger_sequence"] != second_payload["evidence_sequence"]


def test_unresolvable_evidence_never_borrows_a_trigger(database):  # noqa: F811
    seed(database, policy="review_merged")
    # The review reaches ``merged`` through a direct write that records
    # no event at all -- unlike ``merge()``, no ``review.merged`` event
    # is appended.
    database.execute(
        "UPDATE reviews SET state='merged', merge_sha='merge-1' "
        "WHERE review_id='review-1'"
    )

    with database.transaction() as connection:
        # A trigger is supplied, but must never be claimed as evidence.
        bogus_trigger = 424242
        results = reconcile_in(
            connection,
            node_id="roadmap:slice",
            trigger_sequence=bogus_trigger,
            now=NOW,
        )
    assert len(results) == 1
    payload = json.loads(
        database.execute(
            "SELECT payload_json FROM events WHERE event_type='work_graph.reconciled'"
        ).fetchone()[0]
    )
    assert payload["causation"] == "unresolved"
    assert payload["evidence_sequence"] is None
    assert payload["evidence_event_id"] is None
    assert payload["trigger_sequence"] == bogus_trigger
    assert (
        database.execute(
            "SELECT state FROM work_nodes WHERE node_id='roadmap:slice'"
        ).fetchone()[0]
        == "done"
    )


# --- Restart durability and replay no-op ---------------------------------


def test_watermark_and_causation_survive_restart_and_replay_is_a_no_op(
    tmp_path,
):
    from hermes_orchestrator.db import Database

    database_path = tmp_path / "state.db"
    handle = Database.open(database_path)
    try:
        seed(handle, policy="review_merged")
        merge(handle)
        watermark_before_restart = _watermark(handle)
        evidence_sequence = handle.execute(
            "SELECT sequence FROM events WHERE event_type='review.merged'"
        ).fetchone()[0]
    finally:
        handle.close()

    reopened = Database.open(database_path)
    try:
        assert _watermark(reopened) == watermark_before_restart
        results = tick(reopened, now=NOW)
        assert len(results) == 1
        payload = json.loads(
            reopened.execute(
                "SELECT payload_json FROM events "
                "WHERE event_type='work_graph.reconciled'"
            ).fetchone()[0]
        )
        assert payload["evidence_sequence"] == evidence_sequence

        events_before_replay = reopened.execute(
            "SELECT COUNT(*) FROM events"
        ).fetchone()[0]
        # Replaying the same evidence writes nothing new: the node is
        # already ``done`` so no further drift is observed.
        assert tick(reopened, now=NOW + timedelta(minutes=1)) == []
        assert (
            reopened.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            == events_before_replay
        )
        assert (
            reopened.execute(
                "SELECT COUNT(*) FROM events WHERE event_type='work_graph.reconciled'"
            ).fetchone()[0]
            == 1
        )
    finally:
        reopened.close()
