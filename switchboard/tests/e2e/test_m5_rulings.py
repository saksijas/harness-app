# switchboard/tests/e2e/test_m5_rulings.py (stub; Task 13 replaces the bodies)
"""Lock and progress rulings X1 and X2 end to end (spec §11.2 scenario 7).

Failure modes: a deadlock when a LangGraph publish closes the task inside an
action, through finish_delivered, close_task, after_close and _close_workflow
(X1a); two invocations of one thread, from a kick spawned inside a node by
fail_step, manager.stop and run_stopped (X1b); a deadlock or a second question
when M4R's reopen hook guard refuses during a ReadOutput follow-up (X1c); a
heartbeat stall handled between two nodes that restarts the run twice or races
the invocation (X1d); a busy workspace that spins to the recursion limit, or
writes a save per spin, instead of parking after one node (X2a); a persistent
Conflict that loops forever, asks on the first Conflict or never asks (X2b)."""

import pytest

# One entry per world: x1a, x1b, x1c, x1d, x2a, x2b.
ARTIFACT_KEYS = ("m5_rulings", ("worlds",))


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 13")
def test_m5_x1a_publish_closes_without_deadlock(tmp_path, monkeypatch):
    # World(executor="langgraph"); drive a delivery to publish as test_m4_delivery does
    # finish_delivered -> close_task -> after_close -> _close_workflow completes
    #   within asyncio.wait_for(..., 30)
    # assert the task is "done", the workflow "delivered", diverged == 0
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 13")
def test_m5_x1b_one_invocation_per_thread(tmp_path, monkeypatch):
    # World(executor="langgraph"); a step whose run is stopped inside a node
    #   (StepRunEnded -> fail_step -> manager.stop -> run_stopped -> kick)
    # an instrumented counter on LangGraphExecutor._run never exceeds 1 in flight
    # assert the second advance ran after the first finished
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 13")
def test_m5_x1c_reopen_guard_raises_one_question(tmp_path, monkeypatch):
    # M4RWorld(executor="langgraph"); a build run idle with planted agent hook files
    # ReadOutput's follow-up (manager.send) meets the reopen guard
    # assert the hook_config question is raised exactly once, no deadlock
    # assert the graph parks at await_outcome with the question id
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 13")
def test_m5_x1d_stall_serialised_with_invocation(tmp_path, monkeypatch):
    # M4RWorld(executor="langgraph") with the test_m4r_hang setup: a build run hangs
    # the heartbeat's handle_stall runs while the graph invocation is between nodes
    # assert one restart step and one restart run; diverged == 0
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 13")
def test_m5_x2a_busy_workspace_parks_after_one_node(tmp_path, monkeypatch):
    # hold the task's workspace: core.claim_workspace(task_id, holder="test")
    # a start meets WorkspaceBusy: one node execution, at most two saves
    # assert no GraphRecursionError
    # release the holder; the busy timer's re-kick resumes once and the step starts
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 13")
def test_m5_x2b_persistent_conflict_asks_once(tmp_path, monkeypatch):
    # patch a performer to raise Conflict on unchanged rows
    # assert no failure question after the first Conflict
    # assert one failure question (error_kind: internal) after the second Conflict
    pytest.fail("not built yet")
