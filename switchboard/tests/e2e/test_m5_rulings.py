# switchboard/tests/e2e/test_m5_rulings.py (M5 Task 13)
"""Lock and progress rulings X1 and X2 end to end (spec §11.2 scenario 7).

Failure modes: a deadlock when a LangGraph publish closes the task inside an
action, through finish_delivered, close_task, after_close and _close_workflow
(X1a); two invocations of one thread, from a kick spawned inside a node by
fail_step, manager.stop and run_stopped (X1b); a deadlock or a second question
when M4R's reopen hook guard refuses during a ReadOutput follow-up (X1c); a
heartbeat stall handled between two nodes that restarts the run twice or races
the invocation (X1d); a busy workspace that spins to the recursion limit, or
writes a save per spin, instead of parking after one node (X2a); a persistent
Conflict that loops forever, asks on the first Conflict or never asks (X2b).

Every world runs `executor="langgraph"`; a deadlock fails the world within 30
seconds (`m5_harness.settle_within`, which never cancels the engine's work)
instead of hanging the test. "Owns the lock" below is read inside the call:
`engine._owners[wf] is asyncio.current_task()`, i.e. the acting node's task
holds the workflow lock and the call re-entered it (X1).

As built (where the brief and the code differ, the code wins):
- X1b: `StepRunEnded` never stops a run (decide returns it only for a run
  already `stopped`), so the chain "a node stops its step's run" is driven
  through `fail_unexpected`: the plan's `ReadOutput` performer raises once
  (patched), the node asks with `fail_step`, which stops the idle plan run
  (`manager.stop` -> `run_stopped` -> the listener's kick) while the node still
  runs. The kick waits on the executor's invocation lock.
- X1c: the reopen guard is met by a session that must reopen: the build CLI
  exits with its turn (`die`, then `turn_finished`) and left no build.json, so
  `ReadOutput`'s follow-up (`manager.send`) reopens the session, and the
  guard refuses it inside the node (`hook_config_refused` re-enters the lock).
- X1d: "between nodes" is made exact with `m5_harness.SaveGate`: the save
  after the build node started the run is held (the next node has not
  started) while the test drives M4R's gated tick to the silent verdict;
  `handle_stall` runs then, takes the free workflow lock, opens the restart
  step and kicks; the kick waits on the invocation lock; the gate is released.
- X2a (wave review fix): while the test holds the reservation, every busy
  timer re-kick reads the reservation, re-arms the timer and returns: no node
  runs and no save is written; after the release the next re-kick resumes the
  thread once and the build starts.

Artifact: tests/e2e/artifacts/m5_rulings.e2e.json (`worlds.<x1a..x2b>`);
companions artifacts/m5_graph/m5_rulings.<world>.graph.e2e.json.
"""

import asyncio
import json
from datetime import timedelta
from pathlib import Path

from switchboard.workflow import records
from switchboard.workflow.transitions import Conflict
from tests.e2e import m5_harness as m5
from tests.e2e.m4_harness import Agents, World, open_run, to_build
from tests.e2e.m4r_harness import M4RWorld

# One entry per world: x1a, x1b, x1c, x1d, x2a, x2b.
ARTIFACT_KEYS = ("m5_rulings", ("worlds",))
ARTIFACT = "m5_rulings"
TITLE = "Rulings"
BODY = "Make POST /queue answer 409 when the task is runtime-locked."
CODEX_HOOKS = ".codex/hooks.json"
PLANTED = {"type": "command", "command": "touch planted"}


def _owns(engine, wf_id: str) -> bool:
    """The calling task holds the workflow's lock (it re-entered it)."""
    return engine._owners.get(wf_id) is asyncio.current_task()


def _finish(w: World, run: dict) -> None:
    """The run's turn ends; its kicked work must settle within 30 s."""
    w.call(w.manager.turn_finished, run["id"], "done")
    assert m5.settle_within(w, 30), "the engine did not settle: a deadlock"


def _questions(w: World) -> list[dict]:
    """The delivery's workflow questions, oldest first (kind, status, body
    facts that name no time)."""
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT * FROM workflow_questions WHERE workflow_id = ? ORDER BY rowid",
            (w._wf(),),
        ).fetchall()
    )
    out = []
    for r in rows:
        body = json.loads(r["body_json"]) if r["body_json"] else {}
        out.append(
            {
                "id": r["id"],
                "kind": r["kind"],
                "status": r["status"],
                "error_kind": body.get("error_kind"),
                "gate": body.get("gate"),
            }
        )
    return out


def _parked(w: World) -> dict:
    """Where Core recorded the thread: its node and the pause's ids."""
    pos = m5.thread_position(w)
    pause = pos.get("interrupt") or {}
    key = list(pause.get("key") or [])
    return {
        "node": pos["node"],
        "reason": pause.get("reason"),
        "key": ["hold"] if key[:1] == ["hold"] else key[:1],
        "step_id": pause.get("step_id"),
        "run_id": pause.get("run_id"),
        "question_id": pause.get("question_id"),
    }


def _diverged(w: World) -> int:
    return w.call(
        lambda: w.core.conn.execute(
            "SELECT COALESCE(SUM(diverged), 0) FROM graph_threads"
        ).fetchone()[0]
    )


def _end(w: World, world: str) -> None:
    m5.write_group_artifact(w, ARTIFACT, "worlds", world)
    m5.write_companion(w, f"{ARTIFACT}.{world}")


# --- X1a: a publish closes the task inside the publish node ------------------------


def test_m5_x1a_publish_closes_without_deadlock(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        engine, chain = w.engine, []
        real_finish, real_after = engine.finish_delivered, engine.after_close
        real_close = engine._close_workflow

        async def finish_delivered(wf_id: str, **kw) -> None:
            chain.append(["finish_delivered", _owns(engine, wf_id)])
            await real_finish(wf_id, **kw)

        async def after_close(task, status: str) -> None:
            wf = records.workflow_for_task(engine.core, task.id)
            chain.append(["after_close", status, _owns(engine, wf.id)])
            await real_after(task, status)

        async def close_workflow(task, status: str) -> None:
            wf = records.workflow_for_task(engine.core, task.id)
            chain.append(["_close_workflow", status, _owns(engine, wf.id)])
            try:
                await asyncio.wait_for(real_close(task, status), 30)
            except TimeoutError:
                chain.append(["_close_workflow timed out"])
                raise
            chain.append(["_close_workflow completed"])

        engine.finish_delivered = finish_delivered
        engine.after_close = after_close
        engine._close_workflow = close_workflow

        tid = w.admit(TITLE, BODY)
        m5.play_delivery(w, Agents(w))
        assert m5.settle_within(w, 30), "the engine did not settle: a deadlock"
        task = w.api("GET", f"/api/tasks/{tid}").json()
        assert chain == [
            ["finish_delivered", True],
            ["after_close", "done", True],
            ["_close_workflow", "done", True],
            ["_close_workflow completed"],
        ], chain
        assert task["status"] == "done" and w.workflow()["status"] == "delivered"
        assert m5.thread_position(w)["node"] == "__end__"
        assert _diverged(w) == 0 and m5.outbound() == []
        w.record(
            "x1a: the publish node closes the task (the node owns the lock)",
            chain=chain,
            task=task["status"],
            workflow=w.workflow()["status"],
            position=m5.thread_position(w)["node"],
            diverged=_diverged(w),
        )
        _end(w, "x1a")
    finally:
        w.stop()


# --- X1b: a kick spawned inside a node waits for the invocation ---------------------


def test_m5_x1b_one_invocation_per_thread(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        a, engine = Agents(w), w.engine
        ex = engine._executors["langgraph"]
        log: list[list] = []
        flight = {"now": 0, "peak": 0}
        real_run, real_inner = ex.run, ex._run

        async def run(eng, wf_id: str) -> None:
            log.append(["arrive", flight["now"]])
            await real_run(eng, wf_id)

        async def inner(eng, wf_id: str) -> None:
            flight["now"] += 1
            flight["peak"] = max(flight["peak"], flight["now"])
            log.append(["enter", flight["now"]])
            try:
                await real_inner(eng, wf_id)
            finally:
                flight["now"] -= 1
                log.append(["exit", flight["now"]])

        ex.run, ex._run = run, inner
        steps = engine.agent_steps
        real_read, raised = steps.read, []

        async def read(view, step) -> None:
            if step.kind == "plan" and not raised:
                raised.append(step.id)
                raise RuntimeError("the plan output could not be read (patched)")
            await real_read(view, step)

        steps.read = read

        w.admit(TITLE, BODY)
        _, prun = open_run(w, "plan", set())
        assert m5.settle_within(w, 30)
        a.plan(prun, criteria=m5.DEFAULT_CRITERIA)
        log.clear()
        flight["peak"] = 0
        _finish(w, prun)

        qs = _questions(w)
        stopped = w.call(w.core.get_run, prun["id"])
        arrivals = [i for i, e in enumerate(log) if e[0] == "arrive"]
        exits = [i for i, e in enumerate(log) if e[0] == "exit"]
        enters = [i for i, e in enumerate(log) if e[0] == "enter"]
        # the run_stopped kick arrived while the first invocation was in
        # flight, and its invocation entered only after the first exited
        assert len(arrivals) >= 2 and log[arrivals[1]] == ["arrive", 1], log
        assert len(enters) >= 2 and enters[1] > exits[0], log
        assert flight["peak"] == 1, log
        assert raised and stopped.status == "stopped", stopped
        assert [(q["kind"], q["error_kind"]) for q in qs] == [("failure", "internal")]
        parked = _parked(w)
        assert parked["node"] == "await_outcome", parked
        assert parked["question_id"] == qs[0]["id"], parked
        assert _diverged(w) == 0 and m5.outbound() == []
        w.record(
            "x1b: fail_step stops the run inside the plan node; its kick waits",
            invocations=log,
            peak_in_flight=flight["peak"],
            plan_run=stopped.status,
            questions=qs,
            parked=parked,
            diverged=_diverged(w),
        )
        _end(w, "x1b")
    finally:
        w.stop()


# --- X1c: M4R's reopen guard refuses inside ReadOutput's follow-up ------------------


def test_m5_x1c_reopen_guard_raises_one_question(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        a, engine, seen = w.agents, w.engine, set()
        bstep, brun = to_build(w, a, seen)
        assert m5.settle_within(w, 30)
        refused: list[list] = []
        real_refused = engine.hook_config_refused

        async def hook_config_refused(run, result) -> None:
            wf_id = records.get_step(engine.core, run.step_id).workflow_id
            refused.append(["hook_config_refused", _owns(engine, wf_id)])
            await real_refused(run, result)

        engine.hook_config_refused = hook_config_refused
        ws = a.workspace(brun)
        (ws / ".codex").mkdir()
        (ws / CODEX_HOOKS).write_text(
            json.dumps({"hooks": {"Stop": [{"hooks": [PLANTED]}]}})
        )
        resumed = len(w.fake("claude").resumed)
        # The CLI exits with its turn and wrote no build.json: ReadOutput's
        # follow-up has to reopen the session, in the build worktree.
        a.die(brun)
        _finish(w, brun)

        qs = _questions(w)
        guard = [q for q in qs if q["error_kind"] == "hook_config"]
        assert len(guard) == 1 and guard[0]["status"] == "pending", qs
        assert refused == [["hook_config_refused", True]], refused
        assert len(w.fake("claude").resumed) == resumed  # no CLI reopened
        assert not (Path(ws) / "planted").exists()
        failed = next(s for s in w.steps() if s["id"] == bstep["id"])
        assert failed["state"] == "failed"
        assert w.run_of(bstep)["status"] == "stopped"
        parked = _parked(w)
        assert parked["node"] == "await_outcome", parked
        assert parked["question_id"] == guard[0]["id"], parked
        assert _diverged(w) == 0 and m5.outbound() == []
        w.record(
            "x1c: the follow-up's reopen is refused inside the build node",
            refused=refused,
            questions=qs,
            build_step=failed["state"],
            build_run=w.run_of(bstep)["status"],
            cli_reopened=len(w.fake("claude").resumed) - resumed,
            parked=parked,
            diverged=_diverged(w),
        )
        _end(w, "x1c")
    finally:
        w.stop()


# --- X1d: a stall handled between two nodes of an invocation ------------------------


def _tick_to_verdict(w: M4RWorld, limit_minutes: int = 25) -> list:
    """M4R's gated tick, 30 s per iteration, WITHOUT settling the engine (an
    invocation is held on purpose), until the heartbeat's first verdict."""

    async def go() -> list:
        out: list = []
        for _ in range(limit_minutes * 2):
            w.clock.advance(timedelta(seconds=30))
            before = len(w.verdict_log)
            await w.gate.run_once()
            for _, got in w.verdict_log[before:]:
                out.extend(got)
            if out:
                break
        return out

    return w.call(go)


def test_m5_x1d_stall_serialised_with_invocation(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch, executor="langgraph")
    hold = m5.SaveGate(
        lambda v: (
            v.get("last_node") == "build"
            and str(v.get("last_action") or "").startswith("StartAgentStep")
        )
    )
    m5.use_save_gate(w, hold, monkeypatch)
    w.start()
    try:
        a, seen = w.agents, set()
        w.admit(TITLE, BODY)
        _, prun = open_run(w, "plan", seen)
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        # answered without settling: the invocation it kicks is held below
        r = w.api(
            "POST",
            f"/api/questions/{gate['id']}/answer",
            json={"answer": {"action": "approve"}},
        )
        assert r.status_code == 200, r.text
        assert hold.held.wait(30), "the save after the build node never came"
        bstep = w.wait(lambda: w.step("build", "running"), "the build step")
        brun = w.wait(lambda: w.run_of(bstep), "the build run")
        w.mark()
        verdicts = _tick_to_verdict(w)
        assert [v[1] for v in verdicts] == ["silent"], verdicts
        assert verdicts[0][0] == brun["id"]
        wf = w.workflow()["id"]
        ex = w.engine._executors["langgraph"]
        waiting = w.call(lambda: ex._users.get(wf, 0))
        while_held = [
            [s["seq"], s["kind"], s["purpose"], s["state"]] for s in w.steps()
        ]
        restart = w.step("build", "pending", purpose="restart")
        assert restart is not None and w.run_of(restart) is None, while_held
        assert waiting == 2  # the held invocation and the stall's kick
        hold.release(w)
        assert m5.settle_within(w, 60), "the engine did not settle: a deadlock"

        builds = [s for s in w.steps() if s["kind"] == "build"]
        restarts = [s for s in builds if s["purpose"] == "restart"]
        assert (builds[0]["state"], builds[0]["error"]) == ("failed", "stalled: silent")
        assert len(restarts) == 1 and restarts[0]["state"] == "running", builds
        assert [len(w.runs_of_step(s["id"])) for s in builds] == [1, 1]
        rrun = w.run_of(restarts[0])
        assert rrun["id"] != brun["id"] and rrun["status"] == "running"
        stalls = w.stall_rows()
        assert [(s["seq"], s["outcome"]) for s in stalls] == [(1, "restarted")]
        assert stalls[0]["restart_step_id"] == restarts[0]["id"]
        parked = _parked(w)
        assert parked["node"] == "await_outcome" and parked["run_id"] == rrun["id"]
        assert _diverged(w) == 0 and m5.outbound() == []
        w.record(
            "x1d: the stall is handled while the invocation is between nodes",
            verdict=list(verdicts[0][:2]),
            steps_while_held=while_held,
            invocations_waiting_while_held=waiting,
            builds=[[s["purpose"], s["state"], s["error"]] for s in builds],
            runs_per_build=[len(w.runs_of_step(s["id"])) for s in builds],
            stalls=[[s["seq"], s["cause"], s["outcome"]] for s in stalls],
            parked=parked,
            diverged=_diverged(w),
        )
        _end(w, "x1d")
    finally:
        w.stop()


# --- X2a: a busy workspace parks after one node -------------------------------------


def test_m5_x2a_busy_workspace_parks_after_one_node(tmp_path, monkeypatch, caplog):
    w = World(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        a, engine = Agents(w), w.engine
        engine.busy_retry_seconds = 0.2  # the busy timer, in real seconds
        ex = engine._executors["langgraph"]
        phase = {"now": "before"}
        performs: list[list] = []
        invocations: list[list] = []
        busy: list[str] = []
        real_perform, real_inner = engine.perform, ex._run
        real_busy = engine._busy_wait

        async def perform(view, action) -> None:
            performs.append([phase["now"], type(action).__name__])
            await real_perform(view, action)

        async def inner(eng, wf_id: str) -> None:
            before = await m5.thread_saves(w)
            await real_inner(eng, wf_id)
            invocations.append([phase["now"], await m5.thread_saves(w) - before])

        def busy_wait(wf_id: str, exc) -> None:
            busy.append(phase["now"])
            real_busy(wf_id, exc)

        engine.perform, ex._run, engine._busy_wait = perform, inner, busy_wait

        tid = w.admit(TITLE, BODY)
        _, prun = open_run(w, "plan", set())
        a.plan(prun, criteria=m5.DEFAULT_CRITERIA)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        w.wait(lambda: w.call(w.core.held_reservation, tid) is None, "plan released")
        assert w.call(w.core.claim_workspace, tid, holder="test")
        saves_before = m5.save_count(w)
        phase["now"] = "answer"
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        saves_at_park = m5.save_count(w)
        parked = _parked(w)
        assert parked["key"] == ["hold"], parked
        assert parked["reason"] == "workspace busy (a start in flight)", parked
        kinds = [ws.kind for ws in w.call(records.live_workspaces, w.core, tid)]
        phase["now"] = "held"
        w.wait(lambda: busy.count("held") >= 3, "three busy re-kicks", 30)
        assert m5.settle_within(w, 30)
        held_invocations = [n for p, n in invocations if p == "held"]
        assert len(held_invocations) >= 3 and set(held_invocations) == {0}
        saves_while_held = m5.save_count(w) - saves_at_park
        assert saves_while_held == 0
        assert [p for p, _ in performs if p == "held"] == []
        assert w.step("build", "running") is None

        phase["now"] = "released"
        assert w.call(w.core.release_workspace, tid, run_id=None, reason="test done")
        bstep = w.wait(lambda: w.step("build", "running"), "the build start", 30)
        brun = w.wait(lambda: w.run_of(bstep), "the build run")
        assert m5.settle_within(w, 30)
        released = [n for p, n in invocations if p == "released"]
        answer_performs = [name for p, name in performs if p == "answer"]
        # As built (M4's fingerprint, as Python's `_advance`): the first start
        # registers the build worktree before it meets the reservation, which
        # is progress, so the build node runs once more, changes nothing and
        # the thread parks. Bounded: two node executions, three saves.
        assert answer_performs == ["StartAgentStep", "StartAgentStep"], performs
        assert "build" in kinds, kinds
        assert saves_at_park - saves_before == 3
        assert [name for p, name in performs if p == "released"] == ["StartAgentStep"]
        assert released[:1] and released[0] > 0 and set(released[1:]) <= {0}
        assert brun["status"] == "running"
        started = [s.run_id for s, _ in w.fake("claude").started]
        assert started.count(brun["id"]) == 1, started  # the build CLI, once
        assert not [r for r in caplog.records if "did not settle" in r.getMessage()]
        assert _parked(w)["node"] == "await_outcome"
        assert _diverged(w) == 0 and m5.outbound() == []
        w.record(
            "x2a: a held workspace parks the thread; the release resumes it once",
            node_executions_at_answer=answer_performs,
            live_workspaces_at_park=kinds,
            saves_at_answer=saves_at_park - saves_before,
            parked_while_held=parked,
            rekicks_while_held_at_least_3=True,
            saves_while_held=saves_while_held,
            node_executions_while_held=0,
            resumed_after_release=[n > 0 for n in released[:1]],
            node_executions_after_release=[
                name for p, name in performs if p == "released"
            ],
            build_run=brun["status"],
            recursion_limit_hit=False,
            diverged=_diverged(w),
        )
        _end(w, "x2a")
    finally:
        w.stop()


# --- X2b: a persistent Conflict asks once, after the second -------------------------


def test_m5_x2b_persistent_conflict_asks_once(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        a, engine = Agents(w), w.engine
        steps = engine.agent_steps
        real_start, calls = steps.start, []

        async def start(view, step) -> None:
            if step.kind == "build":
                q = records.pending_question(engine.core, view.workflow.id)
                calls.append(None if q is None else q.kind)
                raise Conflict(f"step {step.id} moved (patched: nothing changed)")
            await real_start(view, step)

        steps.start = start
        w.admit(TITLE, BODY)
        _, prun = open_run(w, "plan", set())
        a.plan(prun, criteria=m5.DEFAULT_CRITERIA)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        assert m5.settle_within(w, 30)

        qs = _questions(w)
        failure = [q for q in qs if q["kind"] == "failure"]
        assert calls == [None, None], calls  # no question after the first
        assert [(q["error_kind"], q["status"]) for q in failure] == [
            ("internal", "pending")
        ], qs
        q = w.question()
        assert "moved (patched: nothing changed)" in q["body"]["detail"]
        build = w.step("build")
        assert build["state"] == "failed" and w.run_of(build) is None
        parked = _parked(w)
        assert parked["node"] == "await_outcome"
        assert parked["question_id"] == failure[0]["id"]
        assert _diverged(w) == 0 and m5.outbound() == []
        w.record(
            "x2b: two Conflicts on unchanged rows ask once",
            performer_calls=len(calls),
            pending_at_each_call=calls,
            questions=qs,
            detail=q["body"]["detail"],
            build_step=build["state"],
            parked=parked,
            diverged=_diverged(w),
        )
        _end(w, "x2b")
    finally:
        w.stop()
