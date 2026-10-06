# switchboard/tests/e2e/test_m5_stack_graph.py (stub; Task 15 replaces the bodies)
"""The stack-review graph under LangGraph (spec §2.5, §11.2 scenario 6; B2, X4).

Failure modes: a second run for a PR after a restart between review_pr 2's
output acceptance and its save; StackKind.finish reached twice, or a second
"review ready" notice; a gh write call or a changed remote ref during a stack
review (forbidden_gh_calls must stay empty, remote_refs_unchanged true; a
replayed finish makes one more read-only gh pr view, so no exact call list is
asserted); a closed stack task that leaves the graph waiting, or that runs
_close_workflow twice or deadlocks (X4: the close node runs it once)."""

import pytest

# One entry per world: stack, close. Stack facts equal M4b's findings, plus
# forbidden_gh_calls, remote_refs_unchanged and diverged.
ARTIFACT_KEYS = ("m5_stack_graph", ("worlds",))


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 15")
def test_m5_stack_graph_review_with_restart(tmp_path, monkeypatch):
    # StackWorld(executor="langgraph"), DEFAULT_STACK (three PRs) plus an
    #   agent-config file in PR 12
    # stack_gate -> allow -> review_pr x3 -> review_combined -> finish
    # arm CrashingSaver.aput for when review_pr 2's output is accepted; World.restart()
    # assert one run per PR after the restart
    # assert the workflow "completed" with one "review ready" notice
    # assert findings equal M4b's facts
    # assert forbidden_gh_calls == [] and remote_refs_unchanged is True
    # assert diverged == 0; outbound connections == []
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 15")
def test_m5_stack_graph_close_world(tmp_path, monkeypatch):
    # a stack review whose task is closed through the API while a review_pr waits
    # patch after_close to fail once
    # the next kick routes to the close node (X4), which runs _close_workflow once
    # assert no deadlock (bounded by asyncio.wait_for)
    # assert the workflow "cancelled" and the thread position "__end__"
    # assert the companion trace contains "close"
    pytest.fail("not built yet")
