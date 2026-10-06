# switchboard/tests/e2e/test_m5_restart_points.py (stub; Task 13 replaces the body)
"""Restart points under LangGraph (spec §4.3, §11.2 scenario 1; B5, B9).

Failure modes: a second agent run for one step after a crash between
start_step_or_wait and the step's CAS (R1); a second output or next step after a
crash between acceptance and the save (R2); a second candidate (R3); a second
push after a crash between the push and its receipt (R4); a second push or no
PR after a crash between the push receipt and the PR (R5); a second PR after a
crash between gh pr create and its receipt (R6); a second "PR opened" notice,
an open task or a live graph position after a crash after deliver_tx (R7); two
build runs after a crash between an applied answer and the graph's resumption
(R8); a lost node write replaying an effect (R9); a second push after a crash
between the before_publish hooks and the push op (R12). Every world must end
delivered with exactly one run per step attempt, one push update, one PR and one
notice."""

import pytest

# One entry per point: point, fired_at, runs_per_step, candidates,
# remote_updates, prs, notices, hook_runs, receipt_adopted, final.
ARTIFACT_KEYS = ("m5_restart_points", ("points",))
POINTS = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R12")


@pytest.mark.parametrize("point", POINTS)
@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 13")
def test_m5_restart_point(tmp_path, monkeypatch, point):
    # World(executor="langgraph"); m5_harness.arm(world, point)
    # run the delivery until the hook fires; kicks off; World.restart()
    # finish the delivery (Agents act as in test_m4_delivery)
    # assert runs started per step attempt == 1, candidates == 1
    # assert bare-remote reflog for sb/<task> has exactly one update
    # assert fake gh PR list length == 1; "PR opened" rows == 1
    # R7: graph_threads position node == "__end__" (X3)
    # R12: hook_runs == 2, pushes == 1
    # assert graph_threads.diverged == 0; outbound connections == []
    # record the point's facts; the last point writes the artifact
    pytest.fail("not built yet")
