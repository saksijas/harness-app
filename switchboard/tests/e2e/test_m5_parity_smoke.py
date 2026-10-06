# switchboard/tests/e2e/test_m5_parity_smoke.py (stub; Task 12 replaces the bodies)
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

This stub writes no artifact of its own: it compares the committed M4 and M4b
artifacts and the generated companions under artifacts/m5_graph/."""

import pytest

# No artifact of its own. The companions are m5_graph/m4_delivery.graph.e2e.json
# and m5_graph/m4b_stack_review.graph.e2e.json (keys: trace, interrupts,
# diverged, outbound_connections).
ARTIFACT_KEYS = (None, ())


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 12")
def test_m5_parity_delivery(tmp_path, monkeypatch):
    # monkeypatch.setenv("SWITCHBOARD_E2E_EXECUTOR", "langgraph")
    # import tests.e2e.test_m4_delivery as m4d (the module, not the function)
    # m4d.test_m4_delivery(tmp_path / "d", monkeypatch)
    # assert the Core artifact equals the committed m4_delivery.e2e.json byte for byte
    # assert the workflow row says executor == "langgraph", one graph_threads row
    # assert the companion m5_graph/m4_delivery.graph.e2e.json exists
    # assert the companion shows diverged == 0 and outbound_connections == []
    # assert the thread's final position is "__end__" and the workflow "delivered"
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 12")
def test_m5_parity_stack_review(tmp_path, monkeypatch):
    # monkeypatch.setenv("SWITCHBOARD_E2E_EXECUTOR", "langgraph")
    # import tests.e2e.test_m4b_stack_review as m4b (the module, not the function)
    # m4b.test_m4b_stack_review(tmp_path / "s", monkeypatch)
    # assert the Core artifact equals the committed m4b_stack_review.e2e.json
    # assert the stack workflow row says executor == "langgraph"
    # assert the companion m5_graph/m4b_stack_review.graph.e2e.json exists
    # assert the companion shows diverged == 0 and outbound_connections == []
    # assert one "review ready" notice, the workflow "completed"
    pytest.fail("not built yet")
