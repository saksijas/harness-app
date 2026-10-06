# switchboard/tests/e2e/test_m5_stack_graph.py (M5 Task 15)
"""The stack-review graph under LangGraph (spec §2.5, §11.2 scenario 6; B2, X4).

Failure modes: a second run for a PR after a restart between review_pr 2's
output acceptance and its save; StackKind.finish reached twice, or a second
"review ready" notice; a gh write call or a changed remote ref during a stack
review (forbidden_gh_calls must stay empty, remote_refs_unchanged true; a
replayed finish makes one more read-only gh pr view, so no exact call list is
asserted); a closed stack task that leaves the graph waiting, or that runs
_close_workflow twice or deadlocks (X4: the close node runs it once); the
graph's findings differing from M4b's (the Python executor's) for the same
stack.

As built: the stack world's findings are compared with a Python twin of the
same stack (no crash), each finding's SHAs named by the snapshot's tokens
(`HEAD_12`, `COMMIT_12_1`), so the two worlds' facts compare exactly.

Artifact: tests/e2e/artifacts/m5_stack_graph.e2e.json (worlds `stack`,
`close`) and the companions artifacts/m5_graph/m5_stack_graph.<world>.graph.e2e.json.
"""

import asyncio
from collections.abc import Callable
from typing import Any

from switchboard.workflow import records
from switchboard.workflow.stack import records as srec
from tests.e2e import m5_harness as m5
from tests.e2e.m4_harness import notices, write_world_artifact
from tests.e2e.m4b_harness import (
    AGENT_CONFIG,
    DEFAULT_STACK,
    StackAgents,
    StackWorld,
    lock_packet,
    post_stack,
    step_outputs,
    step_runs,
    with_files,
)

ARTIFACT = "m5_stack_graph"
# One entry per world: stack, close. Stack facts equal M4b's findings, plus
# forbidden_gh_calls, remote_refs_unchanged and diverged.
ARTIFACT_KEYS = ("m5_stack_graph", ("worlds",))
# The default three-PR stack with agent configuration in PR 12: the stack_gate.
GATED_12 = with_files(DEFAULT_STACK, 12, {".claude/settings.json": AGENT_CONFIG})


def _thread(w: StackWorld) -> records.GraphThread:
    thread = w.call(records.graph_thread, w.core, w._wf())
    assert thread is not None, "the workflow has no graph thread"
    return thread


def _diverged(w: StackWorld) -> int:
    return w.call(
        lambda: w.core.conn.execute(
            "SELECT COALESCE(SUM(diverged), 0) FROM graph_threads"
        ).fetchone()[0]
    )


def _accepted(w: StackWorld, pr: int) -> Callable[[], bool]:
    """PR `pr`'s review_pr step has an accepted output (read on the loop's
    thread, where the saver's hook runs: never `World.call`)."""

    def when() -> bool:
        row = w.core.conn.execute(
            "SELECT 1 FROM step_outputs o JOIN workflow_steps s ON s.id = o.step_id"
            " WHERE s.workflow_id = ? AND s.kind = 'review_pr'"
            " AND o.status = 'accepted'"
            " AND json_extract(s.input_json, '$.pr_number') = ?",
            (w.wf_id, pr),
        ).fetchone()
        return row is not None

    return when


def _findings(w: StackWorld) -> list[list[Any]]:
    """The newest snapshot's findings as M4b's facts, each SHA named by the
    snapshot's token (comparable across worlds)."""
    a = StackAgents(w)
    snap = w.stack_view()["snapshot"]["id"]
    tokens = a._tokens(snap)
    commits = {sha: n for n, sha in tokens.items() if n.startswith("COMMIT_")}
    heads = {sha: n for n, sha in tokens.items() if n.startswith("HEAD_")}

    def read() -> list[list[Any]]:
        return [
            [f.kind, f.scope, f.pr_number, list(f.prs),
             commits.get(f.commit_sha, f.commit_sha),
             heads.get(f.reviewed_sha, f.reviewed_sha),
             f"{f.file}:{f.line_start}-{f.line_end}", f.severity]
            for f in srec.findings_of(w.core, snap)
        ]  # fmt: skip

    return w.call(read)


def _review(w: StackWorld, *, gate: bool, crash_after: int | None) -> dict:
    """The stack reviewed to `completed`: the gate allowed (when there is one),
    each PR bottom first (a lock packet on PR 12), the combined review; a
    crash at the save after PR `crash_after`'s output, then a restart."""
    a = StackAgents(w)
    graph = w.executor == "langgraph"
    r = post_stack(w)
    assert r.status_code == 201, r.text
    snap = r.json()["snapshot"]
    facts: dict[str, Any] = {"agent_config_paths": snap["agent_config_paths"]}
    if gate:
        q = w.wait(w.question, "the stack gate")
        assert q["body"]["gate"] == "stack_config", q["body"]
        if graph:  # act only once the graph paused (a stable companion)
            m5.wait_parked(w, question_id=q["id"])
        facts["gate_steps"] = [[s["kind"], s["state"]] for s in w.steps()]
        assert w.answer(q["id"], {"action": "allow"}).status_code == 200
    steps: dict[int, dict] = {}
    for n in (11, 12, 13):
        if n == crash_after:
            m5.arm_when(w, "aput", _accepted(w, n))
        step, run = w.open_stack_run("review_pr", pr=n)
        steps[n] = step
        if graph:
            m5.wait_parked(w, run_id=run["id"])
        a.stack_verdict(run, packets=[lock_packet()] if n == 12 else [])
        a.finish(run)
        if n == crash_after:
            w.wait(lambda: m5.crashed(w), f"the crash after #{n}'s output", 30)
            w.settle()
            assert step_outputs(w, step["id"]) == [["stack_verdict", "accepted"]]
            # the acceptance opened the next PR's step in its transaction; the
            # dead daemon started no run for it
            nxt = w.stack_step("review_pr", pr=n + 1)
            assert nxt is not None and step_runs(w, nxt["id"]) == [], nxt
            facts["crashed_after"] = [
                [n, w.stack_step("review_pr", pr=n)["state"]],
                [n + 1, nxt["state"], len(step_runs(w, nxt["id"]))],
            ]
            w.restart()
    _, comb = w.open_stack_run("review_combined")
    if graph:
        m5.wait_parked(w, run_id=comb["id"])
    a.stack_verdict(comb)
    a.finish(comb)
    w.wait_status("completed")
    steps[0] = w.stack_step("review_combined")
    facts["runs_per_step"] = {
        str(n or "combined"): len(step_runs(w, s["id"])) for n, s in steps.items()
    }
    return facts


def test_m5_stack_graph_review_with_restart(tmp_path, monkeypatch):
    # The Python twin first (M4b's engine): the findings to compare with.
    (tmp_path / "python").mkdir()
    (tmp_path / "graph").mkdir()
    twin = StackWorld(tmp_path / "python", monkeypatch, stack=GATED_12,
                      executor="python")  # fmt: skip
    twin.start()
    try:
        _review(twin, gate=True, crash_after=None)
        python_findings = _findings(twin)
    finally:
        twin.stop()

    guard = m5.install_socket_guard(monkeypatch)
    w = StackWorld(tmp_path / "graph", monkeypatch, stack=GATED_12,
                   executor="langgraph")  # fmt: skip
    before = w.remote.refs()
    w.start()
    try:
        facts = _review(w, gate=True, crash_after=12)
        assert facts["agent_config_paths"] == [".claude/settings.json"]
        assert [s[0] for s in facts["gate_steps"]] == ["stack_gate"], facts
        assert m5.crashed(w)
        thread = _thread(w)
        assert thread.graph == "review_stack/1"
        # one run per PR and one combined run, the crash notwithstanding
        assert facts["runs_per_step"] == {"11": 1, "12": 1, "13": 1, "combined": 1}
        texts = w.telegram_settled()
        ready = [t for t in texts if t.startswith("Stack review ready")]
        assert len(ready) == 1, texts
        assert [n["text"].split(":")[0] for n in notices(w)].count(
            "Stack review ready"
        ) <= 1
        findings = _findings(w)
        assert findings == python_findings, (findings, python_findings)
        assert w.forbidden_gh_calls() == []
        assert w.remote_refs_unchanged() and w.remote.refs() == before
        assert _diverged(w) == 0
        trace_nodes = sorted({t[0] for t in m5.graph_trace(w)})
        assert {"stack_gate", "review_pr", "review_combined", "finish"} <= set(
            trace_nodes
        ), trace_nodes
        w.record(
            "1 the gated stack reviewed under LangGraph, a crash after #12",
            **facts,
            graph=thread.graph,
            ready_notices=len(ready),
            findings=findings,
            findings_equal_python=True,
            diverged=_diverged(w),
            nodes=trace_nodes,
            **w.stack_facts(),
        )
        assert guard == []
        write_world_artifact(w, ARTIFACT, "stack")
        m5.write_companion(w, f"{ARTIFACT}.stack")
    finally:
        w.stop()


def test_m5_stack_graph_close_world(tmp_path, monkeypatch):
    w = StackWorld(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        r = post_stack(w)
        assert r.status_code == 201, r.text
        step11, run11 = w.open_stack_run("review_pr", pr=11)
        m5.wait_parked(w, run_id=run11["id"])
        wf = w._wf()
        task_id = w.workflow()["task_id"]

        failed: list[str] = []
        closes: list[str] = []
        real_after, real_close = w.engine.after_close, w.engine._close_workflow

        async def after_close(task: Any, status: str) -> None:
            failed.append(status)
            if len(failed) == 1:
                raise RuntimeError("after_close failed once (the T15 world)")
            await real_after(task, status)

        async def close_workflow(task: Any, status: str) -> None:
            closes.append(status)
            await real_close(task, status)

        monkeypatch.setattr(w.engine, "after_close", after_close)
        monkeypatch.setattr(w.engine, "_close_workflow", close_workflow)
        resp = w.api(
            "POST", f"/api/tasks/{task_id}/close", json={"status": "cancelled"}
        )
        assert resp.status_code == 200, resp.text
        w.settle()
        assert failed == ["cancelled"] and closes == []
        assert w.workflow()["status"] == "active"  # the close did not reach it
        assert w.task(task_id)["status"] == "cancelled"
        close_failed = [
            e for e in w.call(w.core.events_for, "task", task_id)
            if e["kind"] == "workflow.close_failed"
        ]  # fmt: skip
        assert len(close_failed) == 1, close_failed
        w.record(
            "1 closed through the API while #11 is reviewed; after_close failed",
            task=task_id,
            run=[w.run_of(step11)["status"]],
            workflow=w.workflow()["status"],
            close_failed=len(close_failed),
        )

        # the next kick routes to the close node, which closes once (X4)
        async def kick_and_settle() -> None:
            w.engine.kick(wf)
            await asyncio.wait_for(w.engine.settle(), 30)  # no deadlock

        w.call(kick_and_settle)
        assert closes == ["cancelled"], closes
        assert w.workflow()["status"] == "cancelled"
        thread = _thread(w)
        assert thread.position["node"] == "__end__", thread.position
        trace = m5.graph_trace(w)
        assert any(t[0] == "close" for t in trace), trace
        w.call(kick_and_settle)  # a later kick finds it ended: nothing again
        assert closes == ["cancelled"] and _thread(w).position["node"] == "__end__"
        assert w.forbidden_gh_calls() == [] and w.remote_refs_unchanged()
        assert _diverged(w) == 0
        w.record(
            "2 the next kick: the close node closes once, the thread ends",
            close_runs=len(closes),
            workflow=w.workflow()["status"],
            position=thread.position["node"],
            close_in_trace=True,
            diverged=_diverged(w),
            forbidden_gh_calls=w.forbidden_gh_calls(),
            remote_refs_unchanged=w.remote_refs_unchanged(),
            checkouts=[[c["kind"], c["released"], c["exists"]] for c in w.checkouts()],
        )
        assert m5.outbound() == []
        write_world_artifact(w, ARTIFACT, "close")
        m5.write_companion(w, f"{ARTIFACT}.close")
    finally:
        w.stop()
