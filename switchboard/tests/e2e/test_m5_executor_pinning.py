# switchboard/tests/e2e/test_m5_executor_pinning.py (stub; Task 14 replaces the bodies)
"""Executor pinning at admission and the one-way repair (spec §7, §11.2
scenario 2; B7).

Failure modes: a Python workflow touched by the graph executor after the
setting changed; a LangGraph workflow silently run by Python; a workflow moved
to another graph version; a draft created before the change admitted under the
old executor; admission choosing LangGraph although acceptance failed, or
refusing a delivery because LangGraph is unavailable; a pinned workflow failed,
or a question raised, because its executor is unavailable (it must only wait,
with the reason); a repair to Python that is not picked up within one tick, or
that deletes the graph thread."""

import pytest

# One entry per world: python_then_langgraph, langgraph_unavailable.
ARTIFACT_KEYS = ("m5_executor_pinning", ("worlds",))


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 14")
def test_m5_pinning_python_then_langgraph(tmp_path, monkeypatch):
    # World 1 starts with delivery.executor: python; admit A, drive it to its build
    # create draft C; rewrite switchboard.yaml with executor: langgraph; World.restart()
    # admit B and start C; restart again while B's review runs; finish A, B and C
    # assert A executor == "python" with no graph_threads row
    # assert B and C executor == "langgraph", graph version deliver/1, one thread each
    # assert one PR each; workflow.admitted events carry the reasons
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 14")
def test_m5_pinning_langgraph_unavailable_and_repair(tmp_path, monkeypatch):
    # World 2: B admitted under LangGraph; restart with deps.require_langgraph
    #   patched to raise ImportError
    # assert B's task detail shows executor.available == false and the reason
    # assert no step failed and no question was raised; A (Python) finishes
    # a new D is admitted: executor python, reason "langgraph unavailable: import: ..."
    # main(["workflow", "executor", B, "python", "--config", ...])
    # engine.rekick_executor_waits(); after one tick B finishes under Python
    # assert B has one PR and its graph thread row is kept
    pytest.fail("not built yet")
