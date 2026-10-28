"""Orchestrator control (E2E): steer, pause, dismiss by cancelling, target an
existing branch or PR, read a task's notes, real progress numbers, and amend
a delivery after approval.

The real daemon in M4R's world (the tick gated by the test, the real
heartbeat, prompts logged), the fake runtimes, the fake `gh` and the bare
"GitHub" remote. Tools are called as the orchestrator's model calls them,
inside a chosen wake (`World.tool`).

Ways it can fail, written down before the code:

Steering (S1)
1. A delivery's plan or build step run cannot be steered from a user wake,
   or a steer leaves no `workflow.steered` record on the delivery.
2. A review step run, a step that is no longer open, a run with a pending
   question, or any non-user wake is steered anyway.
3. `send_to_run mode=interrupt` lets the engine read the interrupted turn
   as the step's output (an output retry is burnt).
4. `interrupt_run` on a step run leaves the delivery running, so the idle
   run's half-done output is read.

Pause (S2)
5. A paused delivery reads the idle run's output, starts a step, raises a
   stall or a cap question as the clock moves, or forgets the pause on a
   restart.
6. Resume does not tell the interrupted agent to carry on, or the delivery
   never reaches `delivered` afterwards.
7. The queue pump starts a paused step that waited for capacity.
8. A pause lands during publication, or from a non-user wake.
9. The pause check lives in Python's loop only (LangGraph drives on).

Dismiss by cancelling (S3)
10. A pending permission, failure or plan-gate question is answered (not
    cancelled), or the close goes ahead without the explicit flag, with
    status done, or in a non-user wake.
11. No `question.dismissed` record names the orchestrator, or the attention
    item stays open.

Targets (S4)
12. A targeted PR's branch is not where the plan and build start, the
    trusted base is not the merge-base, or Switchboard opens a second PR.
13. A fork PR, a closed PR, the default branch, a branch another open
    delivery uses, or another repo's PR is accepted, or leaves a row behind.
14. A push to the branch during the build is force-pushed over.
15. A tool result echoes GitHub's text (a branch name).

Notes (S5)
16. A cancelled task's notes are lost with its worktree, kept readable by
    others (not 0600), or a symlink or hard link is followed.
17. `read_task_notes` reads a path the model names, returns unfenced text,
    or runs in a non-user wake.

Progress (S6)
18. Timings or the ETA are wrong, or worker-written text reaches a
    non-user wake through `progress`.

Amend (S7)
19. A note does not reach later prompts inside the brief, a re-plan answers
    the plan gate, or the orchestrator can approve the new plan.
20. A 4th re-plan, a re-plan during publication, during planning, with a
    pending failure question, or from a non-user wake goes ahead.

Each scenario writes `artifacts/orch_control_<name>.e2e.json`.
"""

import asyncio
import json
import os
import stat
import threading
from pathlib import Path
from typing import Any

from switchboard.orchestrator import policy
from switchboard.workflow import control, github_pr, records
from tests.e2e import m4r_harness
from tests.e2e.m4_harness import (
    SLUG,
    admit_to_build,
    asked,
    commit_build,
    commit_files,
    end_turn,
    git,
    packet,
    wf_events,
)
from tests.e2e.m4r_harness import M4RWorld

SECRET = "WORKER-WROTE-THIS-7f3a"  # worker-written text that must not leak
NOTE = "Also return a JSON body with the 409."


def _text(result: dict) -> str:
    return result["content"][0]["text"]


def _ok(result: dict) -> dict:
    assert not result.get("is_error"), _text(result)
    return json.loads(_text(result))


def _err(result: dict) -> str:
    assert result.get("is_error") is True, _text(result)
    return _text(result)


class World(M4RWorld):
    """M4R's world plus the orchestrator's tools called in a chosen wake."""

    _msgs = 0

    def tool(self, kind: str, name: str, args: dict[str, Any]) -> dict:
        """Call one orchestrator tool inside a wake of `kind`; a user wake
        gets a fresh message id each call (the per-message guards)."""
        assert self.brain is not None
        msg = None
        if kind == "user_message":
            World._msgs += 1
            msg = f"m_{World._msgs:012x}"
        tools = self.brain.tools

        async def go() -> dict:
            with tools.in_wake(kind, msg):
                return await self.brain.call(name, args)

        return self.call(go)

    def events(self, kind: str) -> list[dict]:
        return wf_events(self, kind)

    def kv(self, key: str) -> str | None:
        return self.call(self.core.get_kv, key)

    def waiting_on(self) -> str | None:
        return self.call(self.engine.waiting_reason, self._wf())

    def outputs_of(self, step_id: str) -> int:
        return len(self.rows("SELECT id FROM step_outputs WHERE step_id = ?", step_id))

    def question_row(self, qid: str) -> dict:
        return dict(self.call(self.core.get_question, qid).__dict__)

    def wait_status(self, status: str, seconds: float = 90) -> None:
        self.wait(
            lambda: self.workflow()["status"] == status,
            f"the delivery {status}",
            seconds,
        )


def _run(w: World, name: str, scenario: Any) -> None:
    w.start()
    try:
        scenario(w)
    finally:
        w.stop()
    w.write_artifact(f"orch_control_{name}")


# --- S6 progress ---------------------------------------------------------------


def _deliver(w: World, title: str, plan: int, build: int, review: int) -> str:
    """A dashboard delivery driven to `delivered`, each agent step taking the
    given minutes of the world's clock."""
    a = w.agents
    tid = w.admit(title, f"Make POST /queue answer 409 ({title}).")
    pstep = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(pstep), "the plan run row")
    w.clock.advance(_minutes(plan))
    a.plan(prun, summary=f"{SECRET} plan")
    a.finish(prun, f"{SECRET} plan turn")
    gate = w.wait(w.question, "the plan gate")
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    bstep = w.wait(lambda: w.step("build", "running"), "the build run")
    brun = w.wait(lambda: w.run_of(bstep), "the build run row")
    w.clock.advance(_minutes(build))
    commit_build(a, brun)
    a.finish(brun, f"{SECRET} build turn")
    rstep = w.wait(lambda: w.step("review", "running"), "the review run", 90)
    rrun = w.wait(lambda: w.run_of(rstep), "the review run row")
    w.clock.advance(_minutes(review))
    a.review(rrun, summary=f"{SECRET} review")
    a.finish(rrun, f"{SECRET} review turn")
    w.wait_status("delivered")
    return tid


def _minutes(n: int) -> Any:
    from datetime import timedelta

    return timedelta(minutes=n)


def _no_times(got: Any) -> Any:
    """A progress result as the artifact keeps it: no wall-clock stamps."""
    if isinstance(got, dict):
        return {
            k: _no_times(v)
            for k, v in got.items()
            if k not in ("started_at", "finished_at", "created_at")
        }
    if isinstance(got, list):
        return [_no_times(v) for v in got]
    return got


def test_progress(tmp_path: Path, monkeypatch) -> None:
    _run(World(tmp_path, monkeypatch), "progress", _progress)


def _progress(w: World) -> None:
    assert "progress" in policy.UNGATED_TOOLS
    assert "progress" in policy.NON_USER_SESSION_TOOLS
    _deliver(w, "Queue 409 one", plan=5, build=10, review=3)
    _deliver(w, "Queue 409 two", plan=7, build=20, review=5)
    # a third, mid-build: 6 minutes of plan, 4 of build so far
    a = w.agents
    t3 = w.admit("Queue 409 three", "Make POST /queue answer 409 (three).")
    pstep = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(pstep), "the plan run row")
    w.clock.advance(_minutes(6))
    a.plan(prun, summary=f"{SECRET} plan")
    a.finish(prun, f"{SECRET} plan turn")
    gate = w.wait(w.question, "the plan gate")
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    bstep = w.wait(lambda: w.step("build", "running"), "the build run")
    w.wait(lambda: w.run_of(bstep), "the build run row")
    w.clock.advance(_minutes(4))

    got = _ok(w.tool("user_message", "progress", {"task_id": t3}))
    by_kind = {s["kind"]: s for s in got["steps"]}
    assert by_kind["plan"]["seconds"] == 360
    assert by_kind["build"]["state"] == "running"
    assert by_kind["build"]["elapsed_seconds"] == 240
    assert by_kind["build"]["run"]["status"] == "running"
    assert by_kind["build"]["run"]["turns"] == 0
    assert got["typical_seconds"]["plan"] == 360  # median of 300 and 420
    assert got["typical_seconds"]["build"] == 900  # median of 600 and 1200
    assert got["typical_seconds"]["review"] == 240  # median of 180 and 300
    assert got["remaining_kinds"] == ["freeze", "validate", "review", "publish"]
    # what is left of the build (900 - 240) plus the typical rest
    assert got["eta_seconds"] == 660 + 240
    assert got["paused"] is False
    w.record("1 progress of a delivery mid-build", progress=_no_times(got))

    # the same call in a non-user wake: Core's numbers, no worker text
    raw = _text(w.tool("events", "progress", {"task_id": t3}))
    assert json.loads(raw) == got and SECRET not in raw
    listing = _text(w.tool("run_idle", "progress", {}))
    assert SECRET not in listing
    every = json.loads(listing)
    assert [d["task_id"] for d in every["deliveries"]] == [t3]
    w.record("2 non-user wakes: the same numbers", listing=_no_times(every))

    # a manual task: its run's elapsed time
    made = _ok(
        w.tool(
            "user_message",
            "create_task",
            {"title": "Manual probe", "body": "look", "repo": "app", "start": True},
        )
    )
    w.clock.advance(_minutes(2))
    manual = _ok(w.tool("user_message", "progress", {"task_id": made["task_id"]}))
    assert manual["kind"] == "manual"
    [run] = manual["runs"]
    assert run["run_id"] == made["run_id"] and run["elapsed_seconds"] == 120
    assert run["last_activity_age_seconds"] == 120 and run["turns"] == 0
    w.record("3 a manual task's run", progress=_no_times(manual))
    assert "not found" in _err(w.tool("user_message", "progress", {"task_id": "t_x"}))


# --- S2 pause and resume ----------------------------------------------------------


class _BlockCreate:
    """`gh pr create` held on the daemon's loop until released (the publish
    step is mid-publication meanwhile: its PR op is `attempted`)."""

    def __init__(self, w: World, monkeypatch) -> None:
        self.entered = threading.Event()
        self.release: asyncio.Event | None = None
        real = github_pr.create_pr

        async def held(*args: Any, **kwargs: Any) -> str:
            self.release = asyncio.Event()
            self.entered.set()
            await self.release.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(github_pr, "create_pr", held)

    def let_go(self, w: World) -> None:
        assert self.release is not None
        w.call(self.release.set)


def test_pause_resume(tmp_path: Path, monkeypatch) -> None:
    w = World(tmp_path, monkeypatch, budget={"max_task_minutes": 30})
    w.monkey = monkeypatch
    _run(w, "pause_resume", _pause_resume)


def _pause_resume(w: World) -> None:
    f = admit_to_build(w, w.agents, "Queue 409")
    brun, bstep = f["build_run"], f["build_step"]
    fake = w.fake(brun["runtime"])

    # a non-user wake: refused, nothing moves (failure mode 8)
    msg = _err(w.tool("events", "pause_delivery", {"task_id": f["task"]}))
    assert "user message" in msg
    assert w.kv(control.PAUSE_KV + w._wf()) is None and fake.interrupted == []
    w.record("1 pause in an events wake: refused", error=msg)

    got = _ok(w.tool("user_message", "pause_delivery", {"task_id": f["task"]}))
    assert got["paused"] is True and got["interrupted_run_id"] == brun["id"]
    assert fake.interrupted == [brun["id"]]
    [paused] = w.events("workflow.paused")
    assert paused["by"] == "orchestrator" and paused["message_id"]
    # the interrupted turn ends: the run is idle, its output is not read
    end_turn(w, brun)
    w.settle()
    assert w.call(w.core.get_run, brun["id"]).status == "idle"
    assert w.step("build")["state"] == "running" and w.outputs_of(bstep["id"]) == 0
    assert w.waiting_on() == "paused by the orchestrator"
    snap = _ok(w.tool("user_message", "status", {}))
    assert [d.get("paused") for d in snap["deliveries"]] == [True]
    again = _ok(w.tool("user_message", "pause_delivery", {"task_id": f["task"]}))
    assert again["already_paused"] is True
    w.record("2 paused", result=got, again=again, waiting_on=w.waiting_on())

    # two hours pass: no read, no step, no stall, no cap (failure mode 5)
    steps_before = w.snapshot()["steps"]
    verdicts = w.tick(minutes=120)
    assert verdicts == []
    assert w.question() is None and w.call(w.core.pending_questions) == []
    assert w.step("build")["state"] == "running" and w.outputs_of(bstep["id"]) == 0
    assert w.step("build")["output_retries"] == 0
    assert w.snapshot()["steps"] == steps_before
    w.record("3 two hours later", steps=w.snapshot()["steps"], verdicts=verdicts)

    # the pause survives a restart
    w.restart()
    w.settle()
    assert w.kv(control.PAUSE_KV + w._wf()) is not None
    assert w.waiting_on() == "paused by the orchestrator"
    assert w.outputs_of(bstep["id"]) == 0
    w.record("4 restarted: still paused", waiting_on=w.waiting_on())

    resumed = _ok(w.tool("user_message", "resume_delivery", {"task_id": f["task"]}))
    assert resumed["resumed"] is True and resumed["told_run_id"] == brun["id"]
    prompts = [p["prompt"] for p in w.prompts_for(brun["id"])]
    assert any(control.RESUME_TEXT in p for p in prompts), prompts
    assert w.kv(control.PAUSE_KV + w._wf()) is None
    assert len(w.events("workflow.resumed")) == 1
    msg = _err(w.tool("user_message", "resume_delivery", {"task_id": f["task"]}))
    assert "not paused" in msg
    w.record("5 resumed", result=resumed, again=msg)

    # the agent carries on; the delivery publishes
    commit_build(w.agents, brun)
    w.agents.finish(brun)
    rstep = w.wait(lambda: w.step("review", "running"), "the review run", 90)
    rrun = w.wait(lambda: w.run_of(rstep), "the review run row")
    block = _BlockCreate(w, w.monkey)
    w.agents.review(rrun)
    end_turn(w, rrun)
    w.wait(block.entered.is_set, "gh pr create", 90)
    # mid-publication: pause and re-plan are refused (failure mode 8, S7d)
    msg = _err(w.tool("user_message", "pause_delivery", {"task_id": f["task"]}))
    assert "publication in progress" in msg
    replan = _err(
        w.tool(
            "user_message",
            "amend_delivery",
            {"task_id": f["task"], "note": NOTE, "then": "replan"},
        )
    )
    assert "publication in progress" in replan
    assert w.kv(control.PAUSE_KV + w._wf()) is None
    block.let_go(w)
    w.wait_status("delivered")
    w.record(
        "6 publication: pause and re-plan refused, then delivered",
        pause=msg,
        replan=replan,
        snapshot=w.snapshot(),
    )


def test_pause_capacity(tmp_path: Path, monkeypatch) -> None:
    w = World(tmp_path, monkeypatch)
    w.edit_settings(max_concurrent_runs=1)
    _run(w, "pause_capacity", _pause_capacity)


def _pause_capacity(w: World) -> None:
    hold = _ok(
        w.tool(
            "user_message",
            "create_task",
            {"title": "Holds the slot", "body": "x", "repo": "app", "start": True},
        )
    )
    w.admit("Queue 409", "Make POST /queue answer 409.")
    w.wait(lambda: w.step("plan", "waiting_capacity"), "the plan step to wait")
    got = _ok(
        w.tool("user_message", "pause_delivery", {"task_id": w.workflow()["task_id"]})
    )
    assert got["interrupted_run_id"] is None
    _ok(w.tool("user_message", "stop_run", {"run_id": hold["run_id"]}))
    w.tick(seconds=90)
    plan = w.step("plan")
    assert plan["state"] == "waiting_capacity" and w.run_of(plan) is None
    assert w.waiting_on() == "paused by the orchestrator"
    w.record(
        "1 paused while waiting for capacity: the pump leaves it", plan=plan["state"]
    )
    _ok(w.tool("user_message", "resume_delivery", {"task_id": w.workflow()["task_id"]}))
    w.tick(seconds=30)
    w.wait(lambda: w.step("plan", "running"), "the plan run after resume")
    w.record("2 resumed: the plan starts", steps=w.snapshot()["steps"])


def test_pause_langgraph(tmp_path: Path, monkeypatch) -> None:
    _run(
        World(tmp_path, monkeypatch, executor="langgraph"), "pause_langgraph", _pause_lg
    )


def _pause_lg(w: World) -> None:
    f = admit_to_build(w, w.agents, "Queue 409")
    assert w.workflow()["executor"] == "langgraph"
    brun, bstep = f["build_run"], f["build_step"]
    fake = w.fake(brun["runtime"])
    _ok(w.tool("user_message", "pause_delivery", {"task_id": f["task"]}))
    end_turn(w, brun)
    w.settle()
    w.tick(minutes=30)
    assert w.outputs_of(bstep["id"]) == 0 and w.step("build")["state"] == "running"
    assert w.waiting_on() == "paused by the orchestrator"
    _ok(w.tool("user_message", "resume_delivery", {"task_id": f["task"]}))
    assert fake.sent[-1] == (brun["id"], control.RESUME_TEXT, "queue")
    commit_build(w.agents, brun)
    w.agents.finish(brun)
    rstep = w.wait(lambda: w.step("review", "running"), "the review run", 90)
    rrun = w.wait(lambda: w.run_of(rstep), "the review run row")
    w.agents.review(rrun)
    w.agents.finish(rrun)
    w.wait_status("delivered")
    w.record("1 paused and resumed under LangGraph", snapshot=w.snapshot())


# --- S1 steering ------------------------------------------------------------------


def test_steer(tmp_path: Path, monkeypatch) -> None:
    _run(World(tmp_path, monkeypatch), "steer", _steer)


def _steer(w: World) -> None:
    f = admit_to_build(w, w.agents, "Queue 409")
    brun, task = f["build_run"], f["task"]
    fake = w.fake(brun["runtime"])
    sent0 = len(fake.sent)

    for kind in ("events", "run_idle", "question"):
        msg = _err(w.tool(kind, "send_to_run", {"run_id": brun["id"], "text": "x"}))
        assert "user message" in msg
    assert len(fake.sent) == sent0 and w.events("workflow.steered") == []
    w.record("1 non-user wakes: refused", error=msg)

    got = _ok(
        w.tool(
            "user_message",
            "send_to_run",
            {"run_id": brun["id"], "text": "Also add a docstring."},
        )
    )
    assert got["step_id"] == f["build_step"]["id"] and got["workflow_id"] == w._wf()
    assert fake.sent[-1] == (brun["id"], "Also add a docstring.", "queue")
    [steer] = w.events("workflow.steered")
    assert steer["step_id"] == f["build_step"]["id"] and steer["run_id"] == brun["id"]
    assert steer["mode"] == "queue" and steer["text"] == "Also add a docstring."
    assert steer["message_id"]
    w.record("2 steered (queue)", result=got, event=_event(steer))

    # a pending permission question: only the user answers it
    _, qid = asked(
        w, brun["id"], "permission", {"tool": "Bash", "input": {"command": "ls"}}
    )
    msg = _err(
        w.tool("user_message", "send_to_run", {"run_id": brun["id"], "text": "go"})
    )
    assert "only the user can answer" in msg
    assert "only the user" in _err(
        w.tool("user_message", "interrupt_run", {"run_id": brun["id"]})
    )
    r = w.answer(qid, {"allow": True})
    assert r.status_code == 200, r.text
    w.wait(
        lambda: w.call(w.core.get_run, brun["id"]).status == "running", "running again"
    )
    w.record("3 a pending permission question: refused", error=msg)

    # interrupt mode redirects a running step run; the delivery goes on (S1b).
    # The text waits for the interrupted turn to end, so that turn is never
    # read as the step's output (on any runtime).
    got = _ok(
        w.tool(
            "user_message",
            "send_to_run",
            {"run_id": brun["id"], "text": "Stop; answer 409.", "mode": "interrupt"},
        )
    )
    assert fake.interrupted == [brun["id"]]
    assert fake.sent[-1] != (brun["id"], "Stop; answer 409.", "queue")
    assert w.kv(control.PAUSE_KV + w._wf()) is not None  # held meanwhile
    end_turn(w, brun)  # the interrupted turn ends
    w.settle()
    assert fake.sent[-1] == (brun["id"], "Stop; answer 409.", "queue")
    assert w.call(w.core.get_run, brun["id"]).status == "running"
    assert w.kv(control.PAUSE_KV + w._wf()) is None  # the hold is lifted
    assert w.outputs_of(f["build_step"]["id"]) == 0
    assert w.step("build")["output_retries"] == 0
    held = [_event(e) for e in w.events("workflow.paused")]
    lifted = [_event(e) for e in w.events("workflow.resumed")]
    assert [e["reason"] for e in held] == ["interrupted to steer"]
    assert [e["via"] for e in lifted] == ["steer"]
    w.record("4 interrupt mode: redirected", result=got, held=held, lifted=lifted)

    # a pause asked while a steer's hold is on keeps the delivery paused
    _ok(
        w.tool(
            "user_message",
            "send_to_run",
            {"run_id": brun["id"], "text": "Then the docs.", "mode": "interrupt"},
        )
    )
    adopted = _ok(w.tool("user_message", "pause_delivery", {"task_id": task}))
    assert adopted["already_paused"] is True
    end_turn(w, brun)
    w.settle()
    assert fake.sent[-1] == (brun["id"], "Then the docs.", "queue")
    assert w.kv(control.PAUSE_KV + w._wf()) is not None  # still paused
    again = _ok(w.tool("user_message", "resume_delivery", {"task_id": task}))
    assert again["told_run_id"] is None  # it already had the steer
    assert w.call(w.core.get_run, brun["id"]).status == "running"
    w.record("4b a pause during a steer's hold stays", pause=adopted, resume=again)

    # interrupt_run pauses the delivery (S1c)
    got = _ok(w.tool("user_message", "interrupt_run", {"run_id": brun["id"]}))
    assert got["paused"] is True and "resume_delivery" in got["note"]
    assert fake.interrupted == [brun["id"]] * 3
    end_turn(w, brun)
    w.settle()
    assert w.outputs_of(f["build_step"]["id"]) == 0
    assert w.waiting_on() == "paused by the orchestrator"
    # a paused, idle step run takes a steer; its turn is not read either
    steer2 = _ok(
        w.tool("user_message", "send_to_run", {"run_id": brun["id"], "text": "Go on."})
    )
    commit_build(w.agents, brun)
    end_turn(w, brun)
    w.settle()
    assert w.outputs_of(f["build_step"]["id"]) == 0
    assert w.step("build")["state"] == "running"
    resumed = _ok(w.tool("user_message", "resume_delivery", {"task_id": task}))
    assert resumed["told_run_id"] is None  # it had a turn since the pause
    w.settle()
    build = w.wait(lambda: w.step("build", "succeeded"), "the build accepted", 60)
    assert build["output_retries"] == 0
    w.record(
        "5 interrupt_run paused it; steered while paused; resumed",
        interrupt=got,
        steer=steer2,
        resumed=resumed,
        output_retries=build["output_retries"],
    )

    rstep = w.wait(lambda: w.step("review", "running"), "the review run", 90)
    rrun = w.wait(lambda: w.run_of(rstep), "the review run row")
    msg = _err(
        w.tool("user_message", "send_to_run", {"run_id": rrun["id"], "text": "pass"})
    )
    assert "reviewer independence" in msg
    assert "reviewer independence" in _err(
        w.tool("user_message", "interrupt_run", {"run_id": rrun["id"]})
    )
    gone = _err(
        w.tool("user_message", "send_to_run", {"run_id": brun["id"], "text": "x"})
    )
    assert "no longer open" in gone
    # a pause never interrupts a reviewer (reviewer independence)
    fake_r = w.fake(rrun["runtime"])
    interrupts = len(fake_r.interrupted)
    paused = _ok(w.tool("user_message", "pause_delivery", {"task_id": task}))
    assert paused["interrupted_run_id"] is None
    assert len(fake_r.interrupted) == interrupts
    _ok(w.tool("user_message", "resume_delivery", {"task_id": task}))
    w.record(
        "6 refused: a review run, a closed step; a pause lets the reviewer be",
        review=msg,
        closed=gone,
        paused=paused,
    )


def _event(e: dict) -> dict:
    return {k: v for k, v in e.items() if k != "at"}


# --- S3 dismiss by cancelling -------------------------------------------------------


def test_dismiss(tmp_path: Path, monkeypatch) -> None:
    w = World(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    _run(w, "dismiss", _dismiss)


def _manual(w: World, title: str) -> dict:
    return _ok(
        w.tool(
            "user_message",
            "create_task",
            {"title": title, "body": "look", "repo": "app", "start": True},
        )
    )


def _dismissed(w: World, qid: str) -> list[dict]:
    return [
        _event(e)
        for e in w.call(w.core.events_for, "question", qid)
        if e["kind"] == "question.dismissed"
    ]


def _attention_open(w: World, qid: str) -> int:
    return len(
        w.rows(
            "SELECT key FROM attention_items WHERE key LIKE ? AND closed_at IS NULL",
            f"%{qid}%",
        )
    )


def _dismiss(w: World) -> None:
    # a manual task with a pending permission question (S3a, S3b, S3e)
    m = _manual(w, "Manual with a question")
    _, qid = asked(
        w, m["run_id"], "permission", {"tool": "Bash", "input": {"command": "ls"}}
    )
    close = {"task_id": m["task_id"], "status": "cancelled", "dismiss_question": True}
    msg = _err(w.tool("events", "close_task", close))
    assert "user message" in msg
    plain = _err(
        w.tool(
            "user_message",
            "close_task",
            {"task_id": m["task_id"], "status": "cancelled"},
        )
    )
    assert "dismiss_question=true" in plain
    done = _err(w.tool("user_message", "close_task", {**close, "status": "done"}))
    assert "cancelled" in done
    assert w.question_row(qid)["status"] == "pending"
    assert w.call(w.core.get_task, m["task_id"]).status == "active"
    assert _dismissed(w, qid) == []
    w.record(
        "1 refused: no user wake, no flag, status done",
        events=msg,
        plain=plain,
        done=done,
    )
    got = _ok(w.tool("user_message", "close_task", close))
    assert got["status"] == "cancelled" and got["dismissed"] == [qid]
    q = w.question_row(qid)
    assert q["status"] == "cancelled" and q["answer"] is None
    [d] = _dismissed(w, qid)
    assert d["by"] == "orchestrator" and d["message_id"]
    assert _attention_open(w, qid) == 0
    r = w.answer(qid, {"allow": True})
    assert r.status_code != 200
    w.record(
        "2 cancelled with its permission question dismissed",
        result=got,
        event=d,
        late_answer=r.status_code,
    )

    # a manual task whose run failed: its failure question (close_task)
    f = _manual(w, "Manual that failed")
    w.call(w.manager.failed, f["run_id"], "unknown_error", "boom")
    w.settle()
    fq = w.wait(
        lambda: w.call(w.core.pending_question_for, f["run_id"]), "the failure q"
    )
    got = _ok(
        w.tool(
            "user_message",
            "close_task",
            {"task_id": f["task_id"], "status": "cancelled", "dismiss_question": True},
        )
    )
    assert w.question_row(fq.id)["status"] == "cancelled" and _dismissed(w, fq.id)
    w.record("3 a failed run's failure question dismissed by the close", result=got)

    # stop_run with a failure question (S3d)
    s = _manual(w, "Manual stop")
    w.call(w.manager.failed, s["run_id"], "unknown_error", "boom")
    w.settle()
    sq = w.wait(
        lambda: w.call(w.core.pending_question_for, s["run_id"]), "the failure q"
    )
    assert "dismiss_question=true" in _err(
        w.tool("user_message", "stop_run", {"run_id": s["run_id"]})
    )
    assert "user message" in _err(
        w.tool("events", "stop_run", {"run_id": s["run_id"], "dismiss_question": True})
    )
    assert w.question_row(sq.id)["status"] == "pending"
    got = _ok(
        w.tool(
            "user_message",
            "stop_run",
            {"run_id": s["run_id"], "dismiss_question": True},
        )
    )
    assert got["status"] == "stopped" and got["dismissed"] == [sq.id]
    assert w.question_row(sq.id)["status"] == "cancelled" and _dismissed(w, sq.id)
    w.record("4 stop_run dismissed its failure question", result=got)

    # a delivery waiting on its plan gate (S3c)
    tid = w.admit("Queue 409", "Make POST /queue answer 409.")
    pstep = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(pstep), "the plan run row")
    w.agents.plan(prun)
    w.agents.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    close = {"task_id": tid, "status": "cancelled", "dismiss_question": True}
    assert "user message" in _err(w.tool("question", "close_task", close))
    assert "plan" in _err(
        w.tool("user_message", "close_task", {"task_id": tid, "status": "cancelled"})
    )
    assert w.question_row(gate["id"])["status"] == "pending"
    got = _ok(w.tool("user_message", "close_task", close))
    assert got["dismissed"] == [gate["id"]]
    q = w.question_row(gate["id"])
    assert q["status"] == "cancelled" and q["answer"] is None
    assert w.workflow()["status"] == "cancelled"
    assert w.workflow()["approved_plan_id"] is None
    w.record(
        "5 a delivery's plan gate dismissed, never approved",
        result=got,
        snapshot=w.snapshot(),
    )


# --- S5 notes -----------------------------------------------------------------------


def test_notes(tmp_path: Path, monkeypatch) -> None:
    _run(World(tmp_path, monkeypatch), "notes", _notes)


def _notes(w: World) -> None:
    f = admit_to_build(w, w.agents, "Queue 409")
    brun, task = f["build_run"], f["task"]
    commit_build(w.agents, brun)
    w.agents.finish(brun)
    rstep = w.wait(lambda: w.step("review", "running"), "the review run", 90)
    rrun = w.wait(lambda: w.run_of(rstep), "the review run row")
    w.agents.review(
        rrun,
        verdict="corrections_required",
        packets=[packet("p1", "core/queue.py", (1, 2), "the docstring is missing")],
    )
    w.agents.finish(rrun)
    cstep = w.wait(
        lambda: w.step("build", "running", "correction"), "the correction", 90
    )
    crun = w.wait(lambda: w.run_of(cstep), "the correction run row")
    wt = w.worktree_of(task)
    sb = wt / ".switchboard"
    (sb / "plan.md").write_text("# My plan\n\nDo it.\n")
    (sb / "review.md").write_text("# Review notes\n\nLooks fine.\n")
    (sb / "big.md").write_text("x" * (2 * 1024 * 1024))
    (sb / "link.md").symlink_to(sb / "plan.md")
    (sb / "hard.md").write_text("hard\n")
    os.link(sb / "hard.md", wt.parent / f"{task}-hard-elsewhere")
    w.agents.write(crun, "x.json", {"note": "a step output"})

    # refused outside a user wake (failure mode 17)
    msg = _err(w.tool("events", "read_task_notes", {"task_id": task}))
    assert "user message" in msg
    live = _ok(w.tool("user_message", "read_task_notes", {"task_id": task}))
    live_names = [d["name"] for d in live["docs"]]
    assert "live/plan.md" in live_names and "live/review.md" in live_names
    assert "live/link.md" not in live_names and "live/hard.md" not in live_names
    w.record("1 live notes listed", error=msg, names=live_names)

    _ok(w.tool("user_message", "close_task", {"task_id": task, "status": "cancelled"}))
    assert not wt.exists()
    listed = _ok(w.tool("user_message", "read_task_notes", {"task_id": task}))
    names = [d["name"] for d in listed["docs"]]
    assert names[0] == "brief" and "plan/v1" in names
    assert any(n.startswith("step/") and n.endswith("-build") for n in names)
    assert any(n.startswith("review/") for n in names)
    kept = [n for n in names if n.startswith("kept/")]
    assert any(n.endswith("/plan.md") for n in kept)
    assert any(n.endswith("/review.md") for n in kept)
    assert any(n.endswith("/x.json") for n in kept)
    assert not any(n.endswith(("/link.md", "/hard.md")) for n in kept)
    assert not any(n.startswith("live/") for n in names)
    notes_root = w.state / "notes" / task
    modes = {
        oct(stat.S_IMODE(p.stat().st_mode))
        for p in notes_root.rglob("*")
        if p.is_file()
    }
    assert modes == {"0o600"}
    w.record("2 cancelled: notes kept and listed", docs=listed["docs"])

    review_name = next(n for n in kept if n.endswith("/review.md"))
    doc = _ok(
        w.tool(
            "user_message", "read_task_notes", {"task_id": task, "name": review_name}
        )
    )
    assert doc["text"].startswith("<<<DATA task_notes_untrusted:")
    assert "Looks fine." in doc["text"] and doc["next_offset"] is None
    plan = _ok(
        w.tool("user_message", "read_task_notes", {"task_id": task, "name": "plan/v1"})
    )
    assert "Change the route." in plan["text"]
    w.record("3 read fenced", review=doc, plan=plan)

    big = next(n for n in kept if n.endswith("/big.md"))
    first = _ok(
        w.tool("user_message", "read_task_notes", {"task_id": task, "name": big})
    )
    assert first["next_offset"] == 64 * 1024 and first["size"] > 1024 * 1024
    tail = _ok(
        w.tool(
            "user_message",
            "read_task_notes",
            {"task_id": task, "name": big, "offset": first["size"] - 60},
        )
    )
    assert tail["next_offset"] is None and "truncated" in tail["text"]
    for bad in ("../../etc/passwd", "kept/../x", "live/plan.md", "/etc/hosts"):
        assert "not found" in _err(
            w.tool("user_message", "read_task_notes", {"task_id": task, "name": bad})
        )
    w.record(
        "4 paged, truncated, unknown names refused",
        first={k: v for k, v in first.items() if k != "text"},
        tail=tail,
    )


# --- S4 targets ---------------------------------------------------------------------


class TargetWorld(World):
    def push_branch(
        self, branch: str, files: dict[str, str], base: str = "main"
    ) -> str:
        """Someone else's commit on `branch` (from `base`) on the remote."""
        git(
            "fetch",
            "-q",
            str(self.bare),
            "+refs/heads/*:refs/remotes/bare/*",
            cwd=self.src,
        )
        start = (
            f"bare/{base}"
            if git(
                "rev-parse",
                "-q",
                "--verify",
                f"bare/{branch}",
                cwd=self.src,
                check=False,
            )
            == ""
            else f"bare/{branch}"
        )
        git("checkout", "-q", "-B", branch, start, cwd=self.src)
        sha = commit_files(self.src, files, f"work on {branch}", self.clock)
        git("push", "-q", str(self.bare), f"HEAD:refs/heads/{branch}", cwd=self.src)
        return sha

    def add_pr(self, number: int, branch: str, **over: Any) -> None:
        state = self.gh_state()
        state["prs"].append(
            {
                "number": number,
                "url": f"https://github.com/{SLUG}/pull/{number}",
                "repo": SLUG,
                "state": "OPEN",
                "isDraft": False,
                "headRefOid": self.remote_sha(branch) or "0" * 40,
                "author": {"login": "someone-else"},
                "head": branch,
                "base": "main",
                "title": "Feature from a person",
                "body": "",
                **over,
            }
        )
        state["next"] = max(state.get("next", 1), number + 1)
        self.set_gh(**{k: v for k, v in state.items() if k != "calls"})

    def counts(self) -> tuple[int, int]:
        tasks = len(self.rows("SELECT id FROM tasks"))
        wfs = len(self.rows("SELECT id FROM workflows"))
        return tasks, wfs


def test_target(tmp_path: Path, monkeypatch) -> None:
    _run(TargetWorld(tmp_path, monkeypatch), "target", _target)


def _create(w: World, title: str, target: Any) -> dict:
    return w.tool(
        "user_message",
        "create_delivery",
        {
            "title": title,
            "repo": "app",
            "request": f"Finish {title}.",
            "target": target,
        },
    )


def _drive(w: World, files: dict[str, str]) -> tuple[str, str]:
    """Plan, approve, build `files` on the workflow's branch; returns
    (build head, its parent)."""
    a = w.agents
    pstep = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(pstep), "the plan run row")
    a.plan(prun)
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    bstep = w.wait(lambda: w.step("build", "running"), "the build run")
    brun = w.wait(lambda: w.run_of(bstep), "the build run row")
    head = a.build(brun, files=files, message="finish the feature")
    parent = git("rev-parse", f"{head}^", cwd=a.workspace(brun))
    return head, parent


def _review_to_end(w: World) -> None:
    rstep = w.wait(lambda: w.step("review", "running"), "the review run", 90)
    rrun = w.wait(lambda: w.run_of(rstep), "the review run row")
    w.agents.review(rrun)
    w.agents.finish(rrun)


def _target(w: TargetWorld) -> None:
    from tests.e2e.m4_harness import QUEUE_FILES

    h = w.push_branch("feature/x", {"docs/x.md": "x by a person\n"})
    main2 = w.push_branch("main", {"docs/main.md": "main moved\n"})
    w.add_pr(7, "feature/x")
    w.push_branch("forkish", {"docs/f.md": "f\n"})
    w.add_pr(8, "forkish", headRepositoryOwner={"login": "forker"})
    w.push_branch("closed", {"docs/c.md": "c\n"})
    w.add_pr(9, "closed", state="CLOSED")
    w.push_branch("elsewhere", {"docs/e.md": "e\n"})
    w.add_pr(11, "elsewhere", base="release")  # open, into another base
    base = git("merge-base", h, main2, cwd=w.src)
    before = w.counts()

    refusals = {}
    for name, target in (
        ("fork", {"pr": "app#8"}),
        ("closed", {"pr": "app#9"}),
        ("default", {"branch": "main"}),
        ("other_repo", {"pr": "someone/else#7"}),
        ("missing", {"branch": "no-such-branch"}),
        ("both", {"pr": "app#7", "branch": "feature/x"}),
        ("branch_had_a_pr", {"branch": "closed"}),
        ("branch_has_a_pr", {"branch": "elsewhere"}),
    ):
        refusals[name] = _err(_create(w, f"Refused {name}", target))
    # only on the user's own message, and started at once
    refusals["events_wake"] = _err(
        w.tool(
            "events",
            "create_delivery",
            {"title": "X", "repo": "app", "request": "x", "target": {"pr": 7}},
        )
    )
    refusals["draft"] = _err(
        w.tool(
            "user_message",
            "create_delivery",
            {
                "title": "X",
                "repo": "app",
                "request": "x",
                "target": {"pr": 7},
                "start": False,
            },
        )
    )
    assert w.counts() == before
    assert "fork" in refusals["fork"] and "closed" in refusals["closed"]
    assert "default branch" in refusals["default"]
    assert "another repo" in refusals["other_repo"]
    assert "PR #9" in refusals["branch_had_a_pr"]
    assert "open PR #11" in refusals["branch_has_a_pr"]
    assert "user message" in refusals["events_wake"]
    assert "start=true" in refusals["draft"]
    names = ("forkish", "no-such-branch", "elsewhere", "feature/x")
    assert not any(n in t for n in names for t in refusals.values())
    w.record("1 refused, nothing written", refusals=refusals)

    got = _ok(_create(w, "Finish feature x", {"pr": "app#7"}))
    assert "feature/x" not in json.dumps(got)
    assert got["target"] == {"pr": 7} and got["started"] is True
    wf = w.workflow()
    assert wf["branch"] == "feature/x" and wf["start_sha"] == base
    assert json.loads(w.kv(f"workflow.target_pr.{wf['id']}")) == {"number": 7}
    w.wait(lambda: w.step("plan", "running"), "the plan run")
    plan_ws = w.rows("SELECT sha FROM workspaces WHERE kind = 'plan'")
    assert [r["sha"] for r in plan_ws] == [h]  # the plan checkout is the PR head
    busy = _err(_create(w, "Same branch", {"branch": "feature/x"}))
    assert "another open delivery" in busy and "feature/x" not in busy
    assert w.counts() == (before[0] + 1, before[1] + 1)
    w.record("2 a delivery on PR #7", result=got, busy=busy)

    head, parent = _drive(w, QUEUE_FILES)
    assert parent == h
    w.agents.finish(w.run_of(w.step("build")))
    _review_to_end(w)
    w.wait_status("delivered")
    assert w.remote_sha("feature/x") == head
    assert [p["number"] for p in w.prs()] == [7, 8, 9, 11]  # no new PR
    creates = [c for c in w.gh_state()["calls"] if c[:2] == ["pr", "create"]]
    assert creates == []
    receipt = [e for e in w.events("workflow.delivered")]
    w.record(
        "3 published to PR #7: pushed, adopted, no new PR",
        snapshot=w.snapshot(),
        delivered=[_event(e) for e in receipt],
    )

    # a branch with no PR: exactly one PR from it (S4b)
    w.wf_id = None
    w.push_branch("feature/y", {"docs/y.md": "y by a person\n"})
    got = _ok(_create(w, "Finish feature y", {"branch": "feature/y"}))
    assert got["target"] == {"branch": True} and "feature/y" not in json.dumps(got)
    head, _ = _drive(w, QUEUE_FILES)
    w.agents.finish(w.run_of(w.step("build")))
    _review_to_end(w)
    w.wait_status("delivered")
    ys = [p for p in w.prs() if p["head"] == "feature/y"]
    assert len(ys) == 1 and ys[0]["author"]["login"] == "sb-bot"
    assert w.remote_sha("feature/y") == head
    w.record(
        "4 a branch target opened one PR",
        prs=[[p["number"], p["head"]] for p in w.prs()],
    )

    # someone pushes to the branch mid-build (S4d)
    w.wf_id = None
    w.push_branch("feature/z", {"docs/z.md": "z\n"})
    _ok(_create(w, "Finish feature z", {"branch": "feature/z"}))
    _drive(w, QUEUE_FILES)
    foreign = w.push_branch("feature/z", {"docs/z2.md": "someone pushed\n"})
    w.agents.finish(w.run_of(w.step("build")))
    _review_to_end(w)
    q = w.wait(w.question, "the someone-pushed question", 90)
    assert "someone pushed" in q["body"]["detail"]
    assert w.remote_sha("feature/z") == foreign
    w.record(
        "5 a push mid-build: asked, nothing forced",
        detail=q["body"]["detail"],
        error_kind=q["body"]["error_kind"],
    )


# --- S7 amend -----------------------------------------------------------------------


def test_amend(tmp_path: Path, monkeypatch) -> None:
    _run(World(tmp_path, monkeypatch), "amend", _amend)


def _amend_args(task: str, then: str, note: str = NOTE) -> dict:
    return {"task_id": task, "note": note, "then": then}


def _plan_and_gate(w: World, md: str) -> dict:
    pstep = w.wait(
        lambda: w.step("plan", "running", "revision"), "the revision run", 60
    )
    prun = w.wait(lambda: w.run_of(pstep), "the revision run row")
    w.agents.plan(prun, md=md)
    w.agents.finish(prun)
    return w.wait(w.question, "the plan gate")


def _amend(w: World) -> None:
    f = admit_to_build(w, w.agents, "Queue 409")
    brun, task = f["build_run"], f["task"]
    build_ws = f["build_step"]["workspace_id"]
    worktree = w.worktree_of(task)

    msg = _err(w.tool("events", "amend_delivery", _amend_args(task, "continue")))
    assert "user message" in msg and w.events("workflow.amended") == []
    got = _ok(w.tool("user_message", "amend_delivery", _amend_args(task, "continue")))
    [amended] = w.events("workflow.amended")
    assert amended["note"] == NOTE and amended["then"] == "continue"
    w.record("1 amended (continue)", refused=msg, result=got, event=_event(amended))

    commit_build(w.agents, brun)
    w.agents.finish(brun)
    rstep = w.wait(lambda: w.step("review", "running"), "the review run", 90)
    rrun = w.wait(lambda: w.run_of(rstep), "the review run row")
    [prompt] = [p["prompt"] for p in w.prompts_for(rrun["id"])]
    label = next(x for x in m4r_harness.fence_labels(prompt) if x.startswith("brief"))
    brief = m4r_harness.fenced(prompt, label)
    assert "## Amendments after approval" in brief and NOTE in brief
    w.record("2 the review prompt's brief carries the note", label=label)

    w.agents.review(
        rrun,
        verdict="corrections_required",
        packets=[packet("p1", "core/queue.py", (1, 2), "the docstring is missing")],
    )
    w.agents.finish(rrun)
    cstep = w.wait(
        lambda: w.step("build", "running", "correction"), "the correction", 90
    )
    crun = w.wait(lambda: w.run_of(cstep), "the correction run row")

    # re-plan during a build (S7b)
    got = _ok(w.tool("user_message", "amend_delivery", _amend_args(task, "replan")))
    assert got["replans_used"] == 1
    assert w.call(w.core.get_run, crun["id"]).status == "stopped"
    assert w.call(records.get_step, w.core, cstep["id"]).state == "superseded"
    rev = w.wait(lambda: w.step("plan", "running", "revision"), "the revision step", 60)
    assert rev["input"]["feedback"] == NOTE
    # planning: steer the Planner instead
    planning = _err(
        w.tool("user_message", "amend_delivery", _amend_args(task, "replan"))
    )
    assert "send_to_run" in planning
    gate = _plan_and_gate(w, "# Plan v2\n\n1. Return JSON too.\n")
    # the orchestrator never answers the plan gate
    refused = _err(
        w.tool(
            "user_message", "answer_question", {"question_id": gate["id"], "text": "ok"}
        )
    )
    assert "goes to the operator" in refused
    w.record(
        "3 re-planned during the build",
        result=got,
        planning=planning,
        gate_answer=refused,
    )

    # re-plan while the gate is open (S7c): dismissed, never answered
    got = _ok(
        w.tool(
            "user_message", "amend_delivery", _amend_args(task, "replan", "And log it.")
        )
    )
    q = w.question_row(gate["id"])
    assert (
        q["status"] == "cancelled" and q["answer"] is None and _dismissed(w, gate["id"])
    )
    gate = _plan_and_gate(w, "# Plan v3\n\n1. JSON and a log line.\n")
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    bstep = w.wait(lambda: w.step("build", "running", "initial"), "the new build", 60)
    latest = w.call(records.latest_plan, w.core, w._wf())
    assert w.workflow()["approved_plan_id"] == latest.id
    assert bstep["workspace_id"] == build_ws and w.worktree_of(task) == worktree
    w.record(
        "4 re-planned at the gate; approved by the user; same worktree",
        result=got,
        steps=w.snapshot()["steps"],
    )

    # a run's own pending question (permission): the user answers it first
    brun3 = w.wait(lambda: w.run_of(bstep), "the build run row")
    _, pq = asked(
        w, brun3["id"], "permission", {"tool": "Bash", "input": {"command": "ls"}}
    )
    msg_q = _err(w.tool("user_message", "amend_delivery", _amend_args(task, "replan")))
    assert "answers it first" in msg_q and pq in msg_q
    assert w.question_row(pq)["status"] == "pending"
    assert w.answer(pq, {"allow": True}).status_code == 200
    w.wait(lambda: w.call(w.core.get_run, brun3["id"]).status == "running", "running")
    # a pending failure question: the user answers it first
    w.call(w.manager.stop, brun3["id"])
    w.settle()
    fq = w.wait(w.question, "the failure question")
    msg = _err(w.tool("user_message", "amend_delivery", _amend_args(task, "replan")))
    assert "answers it first" in msg
    assert w.answer(fq["id"], {"action": "retry_step"}).status_code == 200
    w.wait(lambda: w.step("build", "running", "retry"), "the retried build", 60)
    # the third re-plan, then the fourth is refused
    _ok(w.tool("user_message", "amend_delivery", _amend_args(task, "replan", "Third.")))
    gate = _plan_and_gate(w, "# Plan v4\n")
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    w.wait(lambda: w.step("build", "running", "initial"), "the build after v4", 60)
    msg4 = _err(w.tool("user_message", "amend_delivery", _amend_args(task, "replan")))
    assert "3 re-plans" in msg4
    w.record(
        "5 refused: a run's question, a failure question, a fourth re-plan",
        run_question=msg_q,
        failure=msg,
        fourth=msg4,
        replans=len(w.events("workflow.replanned")),
    )


# --- correction cycle 1 ------------------------------------------------------------
# Ways it can fail, written down before the code (review vd_7d63173b82ab):
# 21. A resume asked before the interrupted turn ended clears the hold: the
#     turn's end is then read as the step's output (a retry, or half-done
#     work advances), and a steer still waiting is deleted, unsent.
# 22. A crash after the pause committed, before or after its interrupt
#     reached the runtime, restarts the worker at boot (RunManager.recover
#     resumes running runs) while the delivery still reads as paused.
# 23. A restart while an interrupt-mode steer waits loses its text.
# 24. A re-plan asked while validation runs is refused, or races the
#     check and lets a stale candidate go on to review.


def _no_restart_turn(w: World, run_id: str) -> None:
    prompts = [p["prompt"] for p in w.prompts_for(run_id)]
    assert not any(w.manager.RESTART_PROMPT in p for p in prompts), prompts


def _finish_delivery(w: World, brun: dict) -> None:
    commit_build(w.agents, brun)
    w.agents.finish(brun)
    rstep = w.wait(lambda: w.step("review", "running"), "the review run", 90)
    rrun = w.wait(lambda: w.run_of(rstep), "the review run row")
    w.agents.review(rrun)
    w.agents.finish(rrun)
    w.wait_status("delivered")


def _resume_early(w: World) -> None:
    f = admit_to_build(w, w.agents, "Queue 409")
    brun, task, bstep = f["build_run"], f["task"], f["build_step"]
    fake = w.fake(brun["runtime"])

    # an interrupt-mode steer, then a resume before the interrupted turn ends:
    # the steer's text is kept and sent at the turn's end (failure mode 21)
    _ok(
        w.tool(
            "user_message",
            "send_to_run",
            {"run_id": brun["id"], "text": "Use 409.", "mode": "interrupt"},
        )
    )
    early = _ok(w.tool("user_message", "resume_delivery", {"task_id": task}))
    assert early["waiting_for_turn_end"] is True and early["told_run_id"] is None
    assert w.kv(control.PAUSE_KV + w._wf()) is not None
    end_turn(w, brun)
    w.settle()
    assert fake.sent[-1] == (brun["id"], "Use 409.", "queue")
    assert w.kv(control.PAUSE_KV + w._wf()) is None
    assert w.outputs_of(bstep["id"]) == 0
    w.record(
        "1 steer, early resume: the steer's text went at the turn's end", resume=early
    )

    # pause, then a resume before the interrupted turn ends
    _ok(w.tool("user_message", "pause_delivery", {"task_id": task}))
    early = _ok(w.tool("user_message", "resume_delivery", {"task_id": task}))
    assert early["waiting_for_turn_end"] is True
    assert w.kv(control.PAUSE_KV + w._wf()) is not None  # still held
    end_turn(w, brun)  # the interrupted turn ends now
    w.settle()
    assert fake.sent[-1] == (brun["id"], control.RESUME_TEXT, "queue")
    assert w.kv(control.PAUSE_KV + w._wf()) is None
    assert w.call(w.core.get_run, brun["id"]).status == "running"
    assert w.outputs_of(bstep["id"]) == 0
    assert w.step("build")["output_retries"] == 0
    _finish_delivery(w, brun)
    build = next(s for s in w.steps() if s["id"] == bstep["id"])
    assert build["output_retries"] == 0
    w.record(
        "2 pause, early resume: Core's text at the turn's end; delivered",
        resume=early,
        resumed=[_event(e) for e in w.events("workflow.resumed")],
        snapshot=w.snapshot(),
    )


def test_resume_early(tmp_path: Path, monkeypatch) -> None:
    _run(World(tmp_path, monkeypatch), "resume_early", _resume_early)


def test_resume_early_langgraph(tmp_path: Path, monkeypatch) -> None:
    w = World(tmp_path, monkeypatch, executor="langgraph")
    _run(w, "resume_early_langgraph", _resume_early)
    assert w.executor == "langgraph"


def _pause_restart(w: World) -> None:
    f = admit_to_build(w, w.agents, "Queue 409")
    brun, task, bstep = f["build_run"], f["task"], f["build_step"]

    # the daemon dies after the pause committed, before its interrupt reached
    # the runtime (failure mode 22): the interrupt never happens here
    async def lost(run_id: str) -> None:
        return None

    real = w.manager.interrupt
    w.manager.interrupt = lost
    _ok(w.tool("user_message", "pause_delivery", {"task_id": task}))
    w.manager.interrupt = real
    assert w.call(w.core.get_run, brun["id"]).status == "running"
    assert w.fake(brun["runtime"]).interrupted == []
    w.restart()
    w.settle()
    assert w.call(w.core.get_run, brun["id"]).status == "idle"  # held, no turn
    _no_restart_turn(w, brun["id"])
    assert w.kv(control.PAUSE_KV + w._wf()) is not None
    assert w.waiting_on() == "paused by the orchestrator"
    assert w.tick(minutes=30) == [] and w.outputs_of(bstep["id"]) == 0
    got = _ok(w.tool("user_message", "resume_delivery", {"task_id": task}))
    assert got["told_run_id"] == brun["id"]
    prompts = [p["prompt"] for p in w.prompts_for(brun["id"])]
    assert control.RESUME_TEXT in prompts[-1]
    w.record("1 crash before the interrupt: held at restart, resumed", resume=got)

    # a crash after the interrupt request, before its turn ended
    _ok(w.tool("user_message", "pause_delivery", {"task_id": task}))
    assert w.fake(brun["runtime"]).interrupted == [brun["id"]]
    w.restart()
    w.settle()
    assert w.call(w.core.get_run, brun["id"]).status == "idle"
    _no_restart_turn(w, brun["id"])
    got = _ok(w.tool("user_message", "resume_delivery", {"task_id": task}))
    assert got["told_run_id"] == brun["id"]
    assert control.RESUME_TEXT in w.prompts_for(brun["id"])[-1]["prompt"]
    w.record("2 crash after the interrupt: held at restart, resumed", resume=got)

    # an interrupt-mode steer waiting when the daemon dies (failure mode 23)
    _ok(
        w.tool(
            "user_message",
            "send_to_run",
            {"run_id": brun["id"], "text": "Keep the 409.", "mode": "interrupt"},
        )
    )
    w.restart()
    w.settle()
    _no_restart_turn(w, brun["id"])
    assert "Keep the 409." in w.prompts_for(brun["id"])[-1]["prompt"]
    assert w.kv(control.PAUSE_KV + w._wf()) is None  # its hold lifted
    assert w.call(w.core.get_run, brun["id"]).status == "running"
    assert w.outputs_of(bstep["id"]) == 0
    _finish_delivery(w, brun)
    build = next(s for s in w.steps() if s["id"] == bstep["id"])
    assert build["output_retries"] == 0
    w.record(
        "3 crash while a steer waited: its text went after restart; delivered",
        held=[_event(e) for e in w.events("workflow.held_on_restart")],
        snapshot=w.snapshot(),
    )


def test_pause_restart(tmp_path: Path, monkeypatch) -> None:
    _run(World(tmp_path, monkeypatch), "pause_restart", _pause_restart)


def _blocked_validation(flag: Path) -> list[dict]:
    import sys

    wait = (
        "import os, time\n"
        f"while not os.path.exists({str(flag)!r}):\n"
        "    time.sleep(0.05)\n"
    )
    return [{"name": "unit", "run": [sys.executable, "-c", wait]}]


def test_replan_during_validation(tmp_path: Path, monkeypatch) -> None:
    flag = tmp_path / "release-validation"
    w = World(tmp_path, monkeypatch, validation=_blocked_validation(flag))
    w.flag = flag
    _run(w, "replan_validation", _replan_validation)


def _replan_validation(w: World) -> None:
    f = admit_to_build(w, w.agents, "Queue 409")
    brun, task = f["build_run"], f["task"]
    build_ws = f["build_step"]["workspace_id"]
    commit_build(w.agents, brun)
    end_turn(w, brun)
    vstep = w.wait(lambda: w.step("validate", "running"), "validation running", 90)
    # the check holds the workflow lock: the re-plan is held, not refused
    got = _ok(w.tool("user_message", "amend_delivery", _amend_args(task, "replan")))
    assert got["deferred"] is True
    assert w.kv(control.PAUSE_KV + w._wf()) is not None
    assert w.step("plan", purpose="revision") is None
    w.flag.write_text("go")  # validation ends
    rev = w.wait(lambda: w.step("plan", "running", "revision"), "the revision plan", 90)
    assert rev["input"]["feedback"] == NOTE
    assert w.step("validate")["id"] == vstep["id"]
    review = w.step("review")
    assert review is not None and review["state"] == "superseded"
    assert w.run_of(review) is None  # the stale candidate was never reviewed
    assert w.kv(control.PAUSE_KV + w._wf()) is None
    assert len(w.events("workflow.replanned")) == 1
    gate = _plan_and_gate(w, "# Plan v2\n\n1. JSON too.\n")
    refused = _err(
        w.tool(
            "user_message", "answer_question", {"question_id": gate["id"], "text": "ok"}
        )
    )
    assert "goes to the operator" in refused
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    bstep = w.wait(lambda: w.step("build", "running", "initial"), "the new build", 60)
    assert bstep["workspace_id"] == build_ws
    w.record(
        "1 re-plan during validation: held, then planned; the user approved",
        result=got,
        steps=w.snapshot()["steps"],
        resumed=[_event(e) for e in w.events("workflow.resumed")],
    )


# end correction cycle 1


# --- correction cycle 2 ------------------------------------------------------------
# Ways it can fail, written down before the code (review vd_619c41a7a225):
# 25. An explicit pause asked while a deferred re-plan holds the delivery is
#     acknowledged, then lifted by the re-plan once validation ends: the
#     revision Planner starts without the user's resume.
# 26. A deferred re-plan's cleanup removes a pause made after its own hold
#     (a resume, then a pause again), by any pause row being there.


def _to_deferred_replan(w: World) -> str:
    """A build committed, validation blocked, a re-plan asked: deferred."""
    f = admit_to_build(w, w.agents, "Queue 409")
    commit_build(w.agents, f["build_run"])
    end_turn(w, f["build_run"])
    w.wait(lambda: w.step("validate", "running"), "validation running", 90)
    got = _ok(
        w.tool("user_message", "amend_delivery", _amend_args(f["task"], "replan"))
    )
    assert got["deferred"] is True
    return f["task"]


def _revision_held(w: World) -> dict:
    """Validation ends; the re-plan runs; its Planner does not start."""
    w.flag.write_text("go")
    rev = w.wait(lambda: w.step("plan", purpose="revision"), "the revision step", 90)
    w.wait(
        lambda: w.kv(control.REPLAN_KV + w._wf()) is None, "the deferred re-plan", 60
    )
    w.settle()
    w.tick(minutes=5)
    rev = w.step("plan", purpose="revision")
    assert rev["state"] == "pending" and w.run_of(rev) is None  # no Planner turn
    assert w.kv(control.PAUSE_KV + w._wf()) is not None  # the user's pause stays
    assert w.waiting_on() == "paused by the orchestrator"
    review = w.step("review")
    assert review is not None and review["state"] == "superseded"
    assert w.run_of(review) is None
    return rev


def _gate_after_resume(w: World, task: str) -> dict:
    _ok(w.tool("user_message", "resume_delivery", {"task_id": task}))
    gate = _plan_and_gate(w, "# Plan v2\n\n1. JSON too.\n")
    assert "goes to the operator" in _err(
        w.tool(
            "user_message", "answer_question", {"question_id": gate["id"], "text": "ok"}
        )
    )
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    w.wait(lambda: w.step("build", "running", "initial"), "the new build", 60)
    return gate


def test_pause_during_deferred_replan(tmp_path: Path, monkeypatch) -> None:
    flag = tmp_path / "release-validation"
    w = World(tmp_path, monkeypatch, validation=_blocked_validation(flag))
    w.flag = flag
    _run(w, "replan_paused", _replan_paused)


def _replan_paused(w: World) -> None:
    task = _to_deferred_replan(w)
    paused = _ok(w.tool("user_message", "pause_delivery", {"task_id": task}))
    assert paused["already_paused"] is True
    _revision_held(w)  # failure mode 25
    w.record(
        "1 a pause asked while the re-plan waited stays after it ran",
        pause=paused,
        steps=w.snapshot()["steps"],
    )
    _gate_after_resume(w, task)
    w.record(
        "2 resumed: the revision plan, then the user's gate",
        steps=w.snapshot()["steps"],
    )


def test_repause_during_deferred_replan(tmp_path: Path, monkeypatch) -> None:
    flag = tmp_path / "release-validation"
    w = World(tmp_path, monkeypatch, validation=_blocked_validation(flag))
    w.flag = flag
    _run(w, "replan_repaused", _replan_repaused)


def _replan_repaused(w: World) -> None:
    task = _to_deferred_replan(w)
    resumed = _ok(w.tool("user_message", "resume_delivery", {"task_id": task}))
    # the user's resume keeps the re-plan's own hold (no stale review)
    assert resumed["held_for_replan"] is True
    assert w.kv(control.PAUSE_KV + w._wf()) is not None
    again = _ok(w.tool("user_message", "pause_delivery", {"task_id": task}))
    assert again["already_paused"] is True
    _revision_held(w)  # failure mode 26: the replacement pause stays
    w.record(
        "1 resume then pause while the re-plan waited: the pause stays",
        resume=resumed,
        pause=again,
        steps=w.snapshot()["steps"],
    )
    _gate_after_resume(w, task)
    w.record(
        "2 resumed: the revision plan, then the user's gate",
        steps=w.snapshot()["steps"],
    )


# end correction cycle 2
