# switchboard/tests/e2e/test_m5_restart_points.py (M5 Task 13)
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
notice.

How each world runs: `World(executor="langgraph")`, `m5_harness.arm(world,
point)` (the daemon "dies" at the point: `m4_harness.Crash`, then no kick runs),
the delivery played as `test_m4_delivery` plays it (`play_delivery`: plan, gate
approved, build, review approved), one `World.restart()` after the crash, then
the rest of the delivery. The fake runtimes of both daemons are kept, so a run
started twice (a CLI start in each daemon) shows in `starts`.

As built (Task 10's finding, recorded per point as `graph_starts`): a crash in
`aput` (R2, R3) lands after LangGraph applied the node's writes, so after the
restart `aget_state` shows `next=()` and the executor starts the thread again
from Core's initial state (a second `__start__` save; the companion has no row
for the node whose save was lost) instead of replaying that node. Core decides
every action, so nothing is done twice: the assertions below are on the effects
and on Core's outcome, which match the other points'. The brief listed R9 with
them; as built, R9's crash in `aput_writes` loses the node's writes, so that
node is still pending after the restart and is replayed (`graph_starts == 1`),
as a crash inside a node (R1, R4-R6, R8, R12) is. R7's workflow is already
`delivered`, so no invocation runs again and `recover()` records the thread at
`__end__` (X3, `ended_by: core`).

Artifact: tests/e2e/artifacts/m5_restart_points.e2e.json, one entry per point
under `points.<R>`: point, fired_at (the hook and Core when the daemon died),
runs_per_step, starts, candidates, remote_updates, prs, notices, telegram,
hook_runs, receipt_adopted, graph_starts and final. Companions:
artifacts/m5_graph/m5_restart_points.<R>.graph.e2e.json.
"""

import pytest

from switchboard.workflow import records
from tests.e2e import m5_harness as m5
from tests.e2e.m4_harness import Agents, World

# One entry per point: point, fired_at, runs_per_step, candidates,
# remote_updates, prs, notices, hook_runs, receipt_adopted, final.
ARTIFACT_KEYS = ("m5_restart_points", ("points",))
ARTIFACT = "m5_restart_points"
POINTS = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R12")

TITLE = "Restart points"
BODY = "Make POST /queue answer 409 when the task is runtime-locked."
# The points whose crash lands in `aput`, after the node's writes (T10).
SAVER_POINTS = ("R2", "R3")


def _core_now(w: World) -> dict:
    """Core as the dead daemon left it (no ids: steps, ops, candidates)."""
    snap = w.snapshot()
    return {
        "workflow": snap["workflow"],
        "steps": [[seq, kind, state] for seq, kind, _, state in snap["steps"]],
        "ops": snap["ops"],
        "candidates": [[seq, status] for seq, status, _ in snap["candidates"]],
    }


def _receipts(w: World) -> dict:
    """`{op kind: receipt["adopted"]}` for the publication ops."""
    ops = w.call(records.ops_of, w.core, w._wf())
    return {o.kind: bool((o.receipt or {}).get("adopted")) for o in ops}


def _ended_by(w: World) -> str:
    """Who recorded the thread's END: "core" (X3's end_graph_thread) or the
    graph's own last position."""
    events = w.call(w.core.events_for, "workflow", w._wf())
    return "core" if any(e["kind"] == "graph.thread_ended" for e in events) else "graph"


@pytest.mark.parametrize("point", POINTS)
def test_m5_restart_point(tmp_path, monkeypatch, point):
    w = World(tmp_path, monkeypatch, executor="langgraph")
    arm = m5.arm(w, point)
    m5.enable_reflog(w)
    w.start()
    try:
        tid = w.admit(TITLE, BODY)
        fired: dict = {}
        played = m5.play_delivery(
            w, Agents(w), on_crash=lambda: fired.update(_core_now(w))
        )
        w.settle()
        w.wait(
            lambda: any(t.startswith("PR opened: ") for t in w.telegram_texts()),
            "the PR opened notice on Telegram",
        )
        w.settle()
        assert arm.fired and played["restarted"], point
        got = m5.effects(w)
        starts = m5.run_starts(w, played["runtimes"])
        texts = w.telegram_texts()
        task = w.api("GET", f"/api/tasks/{tid}").json()
        position = m5.thread_position(w)

        # one run per step attempt, each run's CLI started once
        assert all(n == 1 for n in got["runs_per_step"].values()), got
        assert all(s["started"] == 1 for s in starts.values()), starts
        assert sorted(got["outputs_accepted"].values()) == [1, 1, 1], got
        assert len(got["candidates"]) == 1, got
        assert got["remote_updates"] == 1 and got["prs"] == 1, got
        assert [n.split(":")[0] for n in got["notices"]] == ["PR opened"], got
        assert sum(t.startswith("PR opened") for t in texts) == 1, texts
        assert got["hook_runs"] == (2 if point == "R12" else 0), got
        receipts = _receipts(w)
        if point == "R1":  # the plan run was resumed (adopted), never restarted
            plan = next(v for k, v in starts.items() if k.endswith(":plan"))
            assert plan == {"started": 1, "resumed": 1}, starts
        if point == "R4":
            assert receipts["push"] is True, receipts  # reconciled, adopted
        if point == "R6":
            assert receipts["pr"] is True, receipts  # found by its head, adopted
        if point == "R8":
            build = [k for k in got["runs_per_step"] if k.endswith(":build")]
            assert len(build) == 1, got
        assert w.workflow()["status"] == "delivered" and task["status"] == "done"
        assert position["node"] == "__end__", position
        if point == "R7":
            assert _ended_by(w) == "core", "recover() records the END (X3)"
        assert got["diverged"] == 0 and m5.outbound() == [], got
        assert m5.graph_starts(w) == (2 if point in SAVER_POINTS else 1)

        w.record(
            f"{point}: crash at {arm.where}, restart, delivered",
            point=point,
            fired_at={"hook": arm.where, **fired},
            runs_per_step=got["runs_per_step"],
            starts=starts,
            outputs_accepted=got["outputs_accepted"],
            candidates=got["candidates"],
            remote_updates=got["remote_updates"],
            prs=got["prs"],
            notices=[n.split(":")[0] for n in got["notices"]],
            telegram=texts,
            hook_runs=got["hook_runs"],
            receipt_adopted=receipts,
            graph_starts=m5.graph_starts(w),
            final={
                "workflow": w.workflow()["status"],
                "task": task["status"],
                "position": position["node"],
                "ended_by": _ended_by(w),
                "diverged": got["diverged"],
                "outbound_connections": m5.outbound(),
            },
        )
        m5.write_group_artifact(w, ARTIFACT, "points", point)
        m5.write_companion(w, f"{ARTIFACT}.{point}")
    finally:
        w.stop()
