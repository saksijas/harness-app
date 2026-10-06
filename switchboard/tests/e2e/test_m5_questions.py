# switchboard/tests/e2e/test_m5_questions.py (Task 14)
"""The question bridge under LangGraph (spec §2.3, §11.2 scenario 3; B6, X3).

Failure modes: an answer travelling through the graph (Command(resume=...))
instead of through Core; a stale approve (an older plan version after an
operator edit) accepted, or changing the position or the save count; the
orchestrator's answer_question on a workflow question accepted; a forged
resume (the executor's run called directly with nothing changed) that opens a
step; Approve starting two build runs; a manual or cancel answer that leaves
the thread parked or needs a graph invocation to end (X3: Core ends the thread
itself, writing one graph.thread_ended and no new save).

Each test is one world; its transcript is `worlds.<name>` of
`artifacts/m5_questions.e2e.json` (`write_world_artifact`) and its graph
companion `artifacts/m5_graph/m5_questions.<name>.graph.e2e.json`."""

from switchboard.orchestrator.tools import NOT_ROUTINE
from tests.e2e import m5_harness as m5
from tests.e2e.m4_harness import Agents, World, wf_events, write_world_artifact
from tests.e2e.test_m4_cap import Cycles, _cap_facts

# One entry per world: gate, cap_one_more_cycle, cap_manual, cap_cancel.
ARTIFACT_KEYS = ("m5_questions", ("worlds",))


def _unchanged(w: World, wf: str) -> dict:
    """What a refused or ignored call must not change: the thread's save count
    and position, its invocations, and the delivery's rows."""
    thread = m5.thread_row(w, wf)
    return {
        "saves": m5.save_counts(w, wf),
        "position": thread["position"],
        "invocations": thread["invocations"],
        "steps": [[s["seq"], s["kind"], s["state"]] for s in w.steps()],
        "question": [q["id"] for q in [w.question()] if q],
        # the workflow's own events (an audit row of the orchestrator's refused
        # tool call is about the orchestrator, not the delivery)
        "events": w.call(
            lambda: w.core.conn.execute(
                "SELECT COUNT(*) FROM events WHERE subject_type = 'workflow'"
                " AND subject_id = ?",
                (wf,),
            ).fetchone()[0]
        ),
    }


def _pause(thread: dict) -> dict:
    pause = thread["interrupt"]
    return {
        "node": thread["node"],
        "reason": pause["reason"],
        "step_id": pause["step_id"],
        "run_id": pause["run_id"],
        "question_id": pause["question_id"],
    }


def test_m5_questions_plan_gate(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        a = Agents(w)
        # 1. the plan gate: the thread parks at await_outcome with the gate's
        #    question id.
        tid = w.admit("Queue 409", "Make POST /queue on a locked task answer 409.")
        wf = w.wf_id
        plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
        prun = w.wait(lambda: w.run_of(plan), "the plan run row")
        a.plan(prun, criteria=["POST /queue answers 409 for a locked task"])
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        w.settle()
        assert gate["kind"] == "approval" and gate["body"]["gate"] == "plan"
        parked = m5.thread_row(w, wf)
        assert parked["node"] == "await_outcome", parked
        assert parked["interrupt"]["question_id"] == gate["id"]
        assert parked["interrupt"]["reason"] == "waiting for the operator"
        w.record(
            "1 the plan gate: the thread parks at await_outcome with its question",
            task=tid,
            gate={k: gate["body"][k] for k in ("gate", "version", "plan_output_id")},
            parked=_pause(parked),
            threads=m5.thread_count(w),
            saves=m5.save_counts(w, wf),
        )

        # 2. an operator edit bumps the plan version; it does not answer the
        #    gate and it writes no save (Core changed, the wait did not).
        before_edit = _unchanged(w, wf)
        edited = w.api(
            "PUT", f"/api/workflows/{wf}/plan", json={"markdown": "# Edited\n- x"}
        )
        assert edited.status_code == 200, edited.text
        w.settle()
        assert w.question()["id"] == gate["id"] and w.question()["status"] == "pending"
        edit_id = edited.json()["id"]
        assert edit_id != gate["body"]["plan_output_id"]
        after_edit = _unchanged(w, wf)
        edit_events = after_edit.pop("events") - before_edit.pop("events")
        assert after_edit == before_edit, (before_edit, after_edit)
        w.record(
            "2 the operator edits the plan: a new version, the gate still pending",
            edited={k: edited.json()[k] for k in ("id", "kind", "author", "version")},
            saves_unchanged=True,
            position_unchanged=True,
            events_added=edit_events,
        )

        # 3. the stale approve (the version the gate was raised for) is 409:
        #    the question stays pending, the save count and position stay.
        before = _unchanged(w, wf)
        stale = w.api(
            "POST",
            f"/api/questions/{gate['id']}/answer",
            json={
                "answer": {
                    "action": "approve",
                    "plan_output_id": gate["body"]["plan_output_id"],
                }
            },
        )
        assert stale.status_code == 409, stale.text
        w.settle()
        assert _unchanged(w, wf) == before
        assert w.step("build") is None and w.workflow()["approved_plan_id"] is None
        w.record(
            "3 the stale approve is 409; nothing moved",
            stale_status=stale.status_code,
            saves=before["saves"],
            position_unchanged=True,
            question_pending=w.question()["status"] == "pending",
        )

        # 4. the orchestrator's answer_question on the gate is refused (even in
        #    a user wake): the question, the saves and the position stay.
        w.call(
            w.brain.call_in_wake,
            "user_message",
            "answer_question",
            {"question_id": gate["id"], "text": "approve"},
        )
        call = w.brain_calls[-1]
        assert call["tool"] == "answer_question" and call["is_error"] is True
        assert call["result"].startswith(NOT_ROUTINE.format(verb="answered")[:40])
        w.settle()
        assert _unchanged(w, wf) == before
        w.record(
            "4 the orchestrator cannot answer the gate",
            tool=call["tool"],
            is_error=call["is_error"],
            refused_as_not_routine=True,
            question_pending=w.question()["status"] == "pending",
            position_unchanged=True,
        )

        # 5. a forged kick: the executor's run called directly with nothing
        #    changed is a no-op (no resume, no save, no step).
        executor = w.engine._executors["langgraph"]
        w.call(executor.run, w.engine, wf)
        w.call(executor.run, w.engine, wf)
        w.settle()
        assert _unchanged(w, wf) == before
        assert (
            w.step("build") is None
            and w.fake("claude").started[-1][0].run_id == (prun["id"])
        )
        w.record(
            "5 a forged kick with nothing changed is a no-op",
            kicks=2,
            saves=before["saves"],
            position_unchanged=True,
            build_step=None,
        )

        # 6. Approve (the current version) through Core resumes the graph: one
        #    build step, one run.
        before_approve = m5.thread_row(w, wf)["invocations"]
        ok = w.api(
            "POST",
            f"/api/questions/{gate['id']}/answer",
            json={"answer": {"action": "approve", "plan_output_id": edit_id}},
        )
        assert ok.status_code == 200, ok.text
        w.settle()
        build = w.wait(lambda: w.step("build", "running"), "the build run")
        brun = w.wait(lambda: w.run_of(build), "the build run row")
        w.settle()
        assert w.workflow()["approved_plan_id"] == edit_id
        builds = [s for s in w.steps() if s["kind"] == "build"]
        assert len(builds) == 1
        done = m5.effects(w)
        assert done["runs_per_step"][f"{build['seq']}:build"] == 1, done
        assert [s.run_id for s, _ in w.fake("claude").started] == [
            prun["id"],
            brun["id"],
        ]
        running = m5.thread_row(w, wf)
        assert running["node"] == "await_outcome"
        assert running["interrupt"]["run_id"] == brun["id"]
        assert running["interrupt"]["step_id"] == build["id"]
        assert running["invocations"] > before_approve and running["diverged"] == 0
        # the answer never travelled through the graph: every resume it was
        # ever sent is {"cause": "kick"}, and no save holds the answer's text
        resumes = m5.resume_values(w, wf)
        assert resumes and all(r == {"cause": "kick"} for r in resumes), resumes
        # (msgpack strings: "approved_plan", a state key, is not the answer's
        # "approve", so the needles are the answer's whole strings)
        for needle in (b"\xa6action", b"\xa7approve", b"plan_output_id", b"Edited"):
            assert not m5.saves_contain(w, wf, needle), needle
        w.record(
            "6 approve through Core: the graph resumes, one build run",
            ok_status=ok.status_code,
            approved_plan_id=w.workflow()["approved_plan_id"],
            build_steps=len(builds),
            build_runs=done["runs_per_step"][f"{build['seq']}:build"],
            parked=_pause(running),
            resumes=sorted({tuple(r.items()) for r in resumes}),
            answer_in_saves=False,
            diverged=running["diverged"],
            outbound_connections=m5.outbound(),
        )
        write_world_artifact(w, "m5_questions", "gate")
        m5.write_companion(w, "m5_questions.gate")
    finally:
        w.stop()


# --- the cap question ---------------------------------------------------------


def _at_cap(w: World) -> tuple[Cycles, dict]:
    """Five correction cycles and a sixth review that still requires
    corrections: the cap question, with the thread parked on it."""
    c = Cycles(w)
    q = c.to_cap()
    cap = _cap_facts(w, q)
    w.settle()
    parked = m5.thread_row(w, w.wf_id)
    assert parked["node"] == "await_outcome", parked
    assert parked["interrupt"]["question_id"] == q["id"]
    w.record(
        "1 the sixth review still requires corrections: the cap question",
        cap={k: cap[k] for k in ("error_kind", "actions", "agent_config_paths")},
        parked=_pause(parked),
        cycles=[w.workflow()["cycles_used"], w.workflow()["cycle_cap"]],
        threads=m5.thread_count(w),
    )
    return c, q


def test_m5_questions_cap_one_more_cycle(tmp_path, monkeypatch):
    """World A: one_more_cycle through Core -> a correction build, one run,
    then the review approves and the delivery ends with one PR."""
    w = World(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        c, q = _at_cap(w)
        wf = w.wf_id
        r = w.answer(q["id"], {"action": "one_more_cycle"})
        assert r.status_code == 200, r.text
        cstep = c.correction()
        wfd = w.workflow()
        assert [wfd["cycles_used"], wfd["cycle_cap"]] == [6, 6]
        assert cstep["purpose"] == "correction"
        runs = m5.effects(w)["runs_per_step"]
        assert runs[f"{cstep['seq']}:build"] == 1, runs  # one run for the step
        c.review(verdict="approved")
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        done = m5.effects(w)
        end = m5.thread_row(w, wf)
        assert done["prs"] == 1 and done["diverged"] == 0 and end["diverged"] == 0
        assert end["node"] == "__end__" and m5.thread_count(w) == 1
        assert m5.outbound() == []
        snap = w.snapshot()
        w.record(
            "2 one_more_cycle: cycle 6, one correction build, approved, one PR",
            answer_status=r.status_code,
            correction={"purpose": cstep["purpose"], "runs": 1},
            cycles=snap["cycles"],
            prs=done["prs"],
            diverged=done["diverged"],
            thread=[end["graph"], end["node"], end["diverged"]],
            outbound_connections=m5.outbound(),
            steps=snap["steps"],
        )
        write_world_artifact(w, "m5_questions", "cap_one_more_cycle")
        m5.write_companion(w, "m5_questions.cap_one_more_cycle")
    finally:
        w.stop()


def _ended_by_core(w: World, answer: str, workflow: str, task: str) -> None:
    """The cap question answered `manual` or `cancel`: Core ends the thread
    (X3). No graph invocation, no new save, one graph.thread_ended by Core."""
    _, q = _at_cap(w)
    wf = w.wf_id
    tid = w.workflow()["task_id"]
    executor = w.engine._executors["langgraph"]
    invoked: list[str] = []
    real_run = executor.run

    async def run(engine, wf_id):
        invoked.append(wf_id)
        return await real_run(engine, wf_id)

    executor.run = run
    before = {"saves": m5.save_counts(w, wf), "thread": m5.thread_row(w, wf)}
    r = w.answer(q["id"], {"action": answer})
    assert r.status_code == 200, r.text
    w.settle()
    assert w.workflow()["status"] == workflow
    assert m5.task_detail(w, tid)["status"] == task
    end = m5.thread_row(w, wf)
    assert end["node"] == "__end__", end
    assert end["position"]["reason"] == workflow
    ended = m5.events_of(w, wf, "graph.thread_ended")
    assert len(ended) == 1 and ended[0]["by"] == "core", ended
    assert invoked == []  # the graph was never invoked
    assert end["invocations"] == before["thread"]["invocations"]
    assert m5.save_counts(w, wf) == before["saves"]  # no new save
    assert end["diverged"] == 0 and m5.thread_count(w) == 1
    assert w.prs() == [] and wf_events(w, "workflow.delivered") == []  # nothing out
    snap = w.snapshot()
    w.record(
        f"2 {answer}: Core ends the thread, no graph invocation",
        answer_status=r.status_code,
        workflow=snap["workflow"],
        task_status=task,
        thread={"node": end["node"], "reason": end["position"]["reason"]},
        thread_ended=[[e["by"], e["reason"]] for e in ended],
        graph_invoked=bool(invoked),
        saves={"before": before["saves"], "after": m5.save_counts(w, wf)},
        invocations=[before["thread"]["invocations"], end["invocations"]],
        prs=snap["prs"],
        ops=snap["ops"],
    )
    # a restart leaves it ended, still one event, still no new save
    w.restart()
    w.settle()
    again = m5.thread_row(w, wf)
    assert again["node"] == "__end__" and again["invocations"] == end["invocations"]
    assert len(m5.events_of(w, wf, "graph.thread_ended")) == 1
    assert m5.save_counts(w, wf) == before["saves"]
    w.record(
        "3 a restart: the thread stays ended",
        thread_ended_events=1,
        invocations=again["invocations"],
        saves=m5.save_counts(w, wf),
        outbound_connections=m5.outbound(),
    )


def test_m5_questions_cap_manual(tmp_path, monkeypatch):
    """World B: manual -> the workflow is manual, the task a draft, the thread
    at __end__ by Core (one graph.thread_ended, no new save)."""
    w = World(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        _ended_by_core(w, "manual", "manual", "draft")
        write_world_artifact(w, "m5_questions", "cap_manual")
        m5.write_companion(w, "m5_questions.cap_manual")
    finally:
        w.stop()


def test_m5_questions_cap_cancel(tmp_path, monkeypatch):
    """World C: cancel -> the workflow and the task are cancelled, the thread
    at __end__ by Core (one graph.thread_ended, no new save)."""
    w = World(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        _ended_by_core(w, "cancel", "cancelled", "cancelled")
        write_world_artifact(w, "m5_questions", "cap_cancel")
        m5.write_companion(w, "m5_questions.cap_cancel")
    finally:
        w.stop()
