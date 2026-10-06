# switchboard/tests/e2e/test_m5_questions.py (stub; Task 14 replaces the bodies)
"""The question bridge under LangGraph (spec §2.3, §11.2 scenario 3; B6, X3).

Failure modes: an answer travelling through the graph (Command(resume=...))
instead of through Core; a stale approve (an older plan version after an
operator edit) accepted, or changing the position or the save count; the
orchestrator's answer_question on a workflow question accepted; a forged
resume (the executor's run called directly with nothing changed) that opens a
step; Approve starting two build runs; a manual or cancel answer that leaves
the thread parked or needs a graph invocation to end (X3: Core ends the thread
itself, writing one graph.thread_ended and no new save)."""

import pytest

# One entry per world: gate, cap_one_more_cycle, cap_manual, cap_cancel.
ARTIFACT_KEYS = ("m5_questions", ("worlds",))


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 14")
def test_m5_questions_plan_gate(tmp_path, monkeypatch):
    # World(executor="langgraph"); drive to the plan gate
    # assert the thread parks at await_outcome with the gate's question id
    # an operator edit bumps the plan version; the stale approve is 409
    # assert the save count and the position are unchanged after the 409
    # the orchestrator's answer_question on the gate is refused; state unchanged
    # a forged kick (world.engine._executors["langgraph"].run called directly)
    #   with nothing changed is a no-op
    # Approve resumes the graph and starts exactly one build run
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 14")
def test_m5_questions_cap_one_more_cycle(tmp_path, monkeypatch):
    # World A: the cycle cap question (M4's test_m4_cap setup) under LangGraph
    # answer one_more_cycle through Core
    # assert a correction build step starts; one run; diverged == 0
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 14")
def test_m5_questions_cap_manual(tmp_path, monkeypatch):
    # World B: the cap question; answer manual through Core
    # assert the workflow is "manual" and the task is "draft"
    # assert the thread's position node == "__end__" with one graph.thread_ended
    #   (by: core) and no new save (X3: no invocation)
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 14")
def test_m5_questions_cap_cancel(tmp_path, monkeypatch):
    # World C: the cap question; answer cancel through Core
    # assert the workflow is "cancelled" and the task is "cancelled"
    # assert the thread's position node == "__end__" with one graph.thread_ended
    #   (by: core) and no new save (X3: no invocation)
    pytest.fail("not built yet")
