# switchboard/tests/e2e/test_m5_parity_smoke.py (M5 Task 12)
"""Parity smoke: the M4 and M4b happy paths under LangGraph (spec §11.1, E18, E30).

Failure modes: a graph that starts a step twice on a duplicate run_idle; a
resume that skips a follow-up for a rejected output; a capacity wait that
orders the FIFO queue differently; an M4b StackKind.finish reached twice; a
Core artifact that differs between executors (the executor is never recorded
in a committed M4 artifact); Telegram texts in a different order; a graph
thread left parked on a stale wait; a graph position that disagrees with Core
(diverged != 0); an outbound (non-loopback) connection made by the graph or
its saver.

The module imports the M4 scenario modules and calls their functions as
attributes. Importing the functions by name would make pytest collect them a
second time under the Python executor.

This module writes no artifact of its own: it compares the committed M4 and
M4b artifacts and the generated companions under artifacts/m5_graph/ (the
conftest compares each companion after the test passes)."""

import json
import sqlite3

import tests.e2e.test_m4_delivery as m4d
import tests.e2e.test_m4b_stack_review as m4b
from tests.e2e import m4_harness, m5_harness

# No artifact of its own. The companions are m5_graph/m4_delivery.graph.e2e.json
# and m5_graph/m4b_stack_review.graph.e2e.json (keys: trace, interrupts,
# diverged, outbound_connections).
ARTIFACT_KEYS = (None, ())


def _world_of(name: str) -> m4_harness.World:
    """The LangGraph world that wrote the artifact `name` (the conftest
    records each world's artifact name)."""
    worlds = [
        w
        for w in m5_harness.WORLDS
        if w.executor == "langgraph" and getattr(w, "_m5_artifact", None) == name
    ]
    assert len(worlds) == 1, [getattr(w, "_m5_artifact", None) for w in worlds]
    return worlds[0]


def _rows(world: m4_harness.World, sql: str) -> list[sqlite3.Row]:
    """Core's rows after the scenario stopped its daemon (read-only)."""
    conn = sqlite3.connect(f"file:{world.state / 'sb.db'}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _core_artifact_matches(world: m4_harness.World, name: str) -> None:
    rendered = json.dumps(world.transcript.steps, sort_keys=True, indent=2) + "\n"
    committed = (m4_harness.ARTIFACTS / f"{name}.e2e.json").read_text()
    assert rendered == committed, f"{name}: the Core artifact differs under LangGraph"


def _companion_clean(world: m4_harness.World, name: str) -> dict:
    assert (m5_harness.GRAPH_ARTIFACTS / f"{name}.graph.e2e.json").exists()
    got = m5_harness.parity_companion(world)
    assert got["diverged"] == 0, got
    assert got["outbound_connections"] == [], got
    assert got["trace"], "the graph ran no node"
    return got


def test_m5_parity_delivery(tmp_path, monkeypatch):
    m5_harness.parity_env(monkeypatch)
    (tmp_path / "d").mkdir()
    m4d.test_m4_delivery(tmp_path / "d", monkeypatch)
    w = _world_of("m4_delivery")
    _core_artifact_matches(w, "m4_delivery")
    wfs = _rows(w, "SELECT id, executor, status FROM workflows")
    assert [(r["executor"], r["status"]) for r in wfs] == [("langgraph", "delivered")]
    threads = _rows(w, "SELECT workflow_id, position_json, diverged FROM graph_threads")
    assert [t["workflow_id"] for t in threads] == [wfs[0]["id"]]
    assert json.loads(threads[0]["position_json"])["node"] == "__end__"
    assert threads[0]["diverged"] == 0
    _companion_clean(w, "m4_delivery")


def test_m5_parity_stack_review(tmp_path, monkeypatch):
    m5_harness.parity_env(monkeypatch)
    (tmp_path / "s").mkdir()
    m4b.test_m4b_stack_review(tmp_path / "s", monkeypatch)
    w = _world_of("m4b_stack_review")
    _core_artifact_matches(w, "m4b_stack_review")
    wfs = _rows(w, "SELECT id, kind, executor, status FROM workflows")
    assert [(r["kind"], r["executor"], r["status"]) for r in wfs] == [
        ("review_stack", "langgraph", "completed")
    ]
    threads = _rows(w, "SELECT workflow_id, diverged FROM graph_threads")
    assert [(t["workflow_id"], t["diverged"]) for t in threads] == [(wfs[0]["id"], 0)]
    ready = _rows(
        w,
        "SELECT text FROM messages WHERE direction = 'core_to_user'"
        " AND channel = 'telegram' AND question_id IS NULL"
        " AND text LIKE 'Stack review ready%'",
    )
    assert len(ready) == 1, [r["text"] for r in ready]
    _companion_clean(w, "m4b_stack_review")
