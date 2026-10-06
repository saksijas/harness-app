"""M4R Task 15, scenario 2: long commands on Codex (spec §15 row 2; R2,
F2-F4, F21).

The builder runs on the real CodexRuntime against the scripted app-server
(T3's verbs): a `commandExecution` item opens and stays quiet; the app-server
releases it (`command_done`, then `turn/completed`) when it receives
`turn/interrupt`, which the test sends through the runtime. Its pid is the
app-server's real pid (CodexRuntime.session_pid); the process probe is
scripted for that pid on the world's clock.

Ways it can fail, written before the test:
1. a 40-minute command whose CPU advances is judged anything (`silent` while
   a tool is open, `tool_hung` from a CPU the probe did read, `no_progress`
   from agent time counted while the tool is open): the review's F3, the
   one false stall this milestone must never produce;
2. the command's completion does not reach the engine: the turn never
   finishes, or the build step does not go on to validation and review;
3. a process probe that raises stalls the run, stops the tick, or is not
   recorded (`probe_error` on the heartbeat row); the run is judged
   `tool_hung` right after the probe recovers (the flat clock kept across
   the gap);
4. a command whose CPU is flat for 15 minutes is not `tool_hung` (F2), or
   is judged before;
5. a command whose CPU advances is not `tool_overrun` at 90 minutes (F4),
   or before;
6. the stall policy on top: the first stall (`tool_hung`) does not restart
   the step in a fresh Codex session, the second (`tool_overrun`) does not
   ask exactly one question with Take over first.
"""

from switchboard.core import persona_store
from switchboard.core.personas import PersonaSpec
from tests.e2e.m4_harness import (
    CHANGE,
    codex_log,
    codex_received,
    codex_script,
    write_world_artifact,
)
from tests.e2e.m4r_harness import M4RWorld, spans

ARTIFACT = "m4r_long_command"
SUITE = "python -m pytest -q tests/slow"
E2E = "make e2e"


def _hold(cid: str, command: str) -> list[dict]:
    """A turn whose command opens and is released only by turn/interrupt."""
    return [
        {"command_started": {"id": cid, "command": command}},
        {"wait_interrupt": True},
        {"command_done": {"id": cid, "exit": 0}},
        {"complete": {}},
    ]


def _codex_build(w: M4RWorld, title: str) -> dict:
    """Admission with a Codex builder persona -> plan (Fake Claude) -> gate
    approved -> the build run on the real CodexRuntime, its command open.
    Returns {task, build_step, build_run, pid}."""

    def persona(name: str, role: str, runtime: str, capability: str) -> str:
        spec = PersonaSpec(name=name, role=role, runtime=runtime, capability=capability)
        return w.call(lambda: persona_store.create_persona(w.core, spec).id)

    builder = persona("Codex builder", "build", "codex", "build")
    reviewer = persona("Claude reviewer", "review", "claude", "read_only")
    tid = w.admit(
        title,
        "Make POST /queue answer 409 for a locked task.",
        build=builder,
        review=reviewer,
    )
    plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(plan), "the plan run row")
    w.agents.plan(prun)
    w.agents.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    step = w.wait(lambda: w.step("build", "running"), "the build run", 60)
    run = w.wait(lambda: w.run_of(step), "the build run row")
    assert (run["runtime"], run["account"]) == ("codex", "codex-a")
    return {"task": tid, "build_step": step, "build_run": run, **_opened(w, run)}


def _opened(w: M4RWorld, run: dict) -> dict:
    """Wait until the run's command is open on the heartbeat; its pid."""
    rid = run["id"]
    w.wait(
        lambda: (
            (s := w.call(w.manager.heartbeat.state, rid)) is not None and s.open_tools
        ),
        "the command open on the heartbeat",
        30,
    )
    pid = w.call(w.runtimes["codex"].session_pid, rid)
    assert isinstance(pid, int) and pid > 0
    return {"pid": pid}


def _readings(w: M4RWorld, pid: int) -> list[list]:
    """The CPU readings the probe gave for `pid`: [minute, cpu seconds]."""
    return [
        [round((at - w.origin).total_seconds() / 60, 1), value]
        for at, p, value in w.probe.readings
        if p == pid
    ]


def test_m4r_long_command_advancing_cpu_never_stalls(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch, codex_runtime="app_server")
    log = codex_script(w, {"turns": [_hold("c1", SUITE)]})
    w.start()
    try:
        f = _codex_build(w, "Queue 409 with a long suite")
        run, pid = f["build_run"], f["pid"]
        w.mark()
        w.probe.advancing(pid, per_minute=5)  # T5: +5 CPU-s a minute

        # 1. (1) 40 quiet minutes, the CPU advancing: never judged. At minutes
        # 20-21 the probe raises (3): recorded, no stall, the tick goes on.
        marks: list[tuple[int, str]] = []
        probe_failed: dict = {}
        for minute in range(1, 41):
            if minute == 20:
                w.probe.raises = OSError("ps: timed out")
            parked = w.gate.parked
            got = w.tick(minutes=1)
            assert w.gate.parked == parked + 2  # both iterations ran
            marks.append((minute, ",".join(v[1] for v in got) or "none"))
            if minute == 21:
                row = w.heartbeat(run)
                state = w.call(w.manager.heartbeat.state, run["id"])
                probe_failed = {
                    "probe_error": row["probe_error"],
                    "cpu_measurable": state.cpu_seconds is not None,
                    "pid_alive": state.pid_alive,
                    "open_tools": [t["name"] for t in row["open_tools"]],
                }
                w.probe.raises = None
        assert spans(marks) == [[1, 40, "none"]], marks
        assert probe_failed["probe_error"] == "process probe: OSError: ps: timed out"
        row = w.heartbeat(run)
        assert row["probe_error"] is None and row["open_tools"]
        state = w.call(w.manager.heartbeat.state, run["id"])
        assert state.agent_seconds_since_git == 0  # open-tool time is not agent time

        # 2. (2) the command completes: the turn ends, the step goes on
        head = w.agents.build(run, files=CHANGE, message="queue: 409 for a locked task")
        w.call(w.runtimes["codex"].interrupt, run["id"])
        review = w.wait(lambda: w.step("review", "running"), "the review run", 60)
        build = next(s for s in w.steps() if s["id"] == f["build_step"]["id"])
        assert build["state"] == "succeeded"
        assert w.tick(minutes=1) == []
        assert w.stall_rows() == []
        items = [
            r["recv"]["method"]
            for r in codex_log(log)
            if "recv" in r
            and r["recv"].get("method") in ("turn/start", "turn/interrupt")
        ]
        w.record(
            "a Codex command runs 40 quiet minutes, CPU advancing",
            verdict_per_minute=spans(marks),
            cpu_readings=_readings(w, pid),
            probe_error_case=probe_failed,
            agent_seconds_while_open=0,
            then={
                "build_step": build["state"],
                "head": head,
                "next_step": [review["kind"], review["state"]],
                "stalls": len(w.stall_rows()),
                "app_server_requests": items,
                "turn_starts": len(codex_received(log, "turn/start")),
            },
        )
        write_world_artifact(w, ARTIFACT, "advancing")
    finally:
        w.stop()


def test_m4r_long_command_flat_cpu_hangs_and_advancing_cpu_overruns(
    tmp_path, monkeypatch
):
    w = M4RWorld(tmp_path, monkeypatch, codex_runtime="app_server")
    codex_script(
        w,
        {"launches": [{"turns": [_hold("c1", E2E)]}, {"turns": [_hold("c2", SUITE)]}]},
    )
    w.start()
    try:
        f = _codex_build(w, "Queue 409 with a stuck command")
        run, pid = f["build_run"], f["pid"]
        task_id = f["task"]

        # 1. (4) the CPU flat: tool_hung 15 minutes after the first reading
        w.mark()
        w.probe.flat(pid)
        marks = w.watch(20, minutes=1)
        hung_at = w.minutes()
        assert spans(marks) == [[1, 15, "none"], [16, 16, "tool_hung"]], marks
        [row1] = w.stall_rows()
        assert (row1["cause"], row1["outcome"]) == ("tool_hung", "restarted")
        assert row1["evidence"]["open_tool"] == {"name": "Bash", "minutes": 15}
        assert row1["evidence"]["cpu"] == "flat"
        assert w.call(w.runtimes["codex"].session_pid, run["id"]) is None  # closed
        restart = w.wait(
            lambda: (s := w.step("build", "running", "restart")) and w.run_of(s) and s,
            "the restart run",
            60,
        )
        rrun = w.run_of(restart)
        pid2 = _opened(w, rrun)["pid"]
        assert pid2 != pid and rrun["session_id"] != run["session_id"]
        w.record(
            "a Codex command with its CPU flat: tool_hung, restarted",
            verdict_per_minute=spans(marks),
            verdict_at_minute=hung_at,
            cpu_readings=_readings(w, pid),
            stall={
                "cause": row1["cause"],
                "outcome": row1["outcome"],
                "recommended": row1["recommended"],
                "detail": row1["detail"],
                "evidence": {
                    k: row1["evidence"][k] for k in ("open_tool", "cpu", "pid_alive")
                },
            },
            restart={
                "purpose": restart["purpose"],
                "runtime": rrun["runtime"],
                "fresh_app_server": pid2 != pid,
                "new_thread": rrun["session_id"] != run["session_id"],
            },
        )

        # 2. (5) the restart's command: CPU advancing, overrun at 90 minutes
        w.mark()
        w.probe.advancing(pid2, per_minute=5)
        marks = w.watch(95, minutes=1)
        assert spans(marks) == [[1, 89, "none"], [90, 90, "tool_overrun"]], marks
        rows = w.stall_rows()
        assert [(r["seq"], r["cause"], r["outcome"]) for r in rows] == [
            (1, "tool_hung", "restarted"),
            (2, "tool_overrun", "asked"),
        ]
        # (6) one question, Take over first; asked once
        q = w.question()
        assert q is not None
        assert q["body"]["actions"] == ["manual", "retry_step", "cancel"]
        assert w.tick(minutes=30) == []
        pending = [x for x in w.questions_for(task_id) if x["status"] == "pending"]
        assert [x["id"] for x in pending] == [q["id"]]
        readings = _readings(w, pid2)
        w.record(
            "the restart's command, CPU advancing: tool_overrun at 90 min, asks",
            verdict_per_minute=spans(marks),
            cpu_readings_first_and_last=[readings[0], readings[-1]],
            cpu_reading_count=len(readings),
            stalls=[
                [r["seq"], r["cause"], r["outcome"], r["recommended"], r["detail"]]
                for r in rows
            ],
            question={
                "actions": q["body"]["actions"],
                "recommended": q["body"]["recommended"],
                "labels": q["body"]["labels"],
                "unblock": q["body"]["unblock"]["sentence"],
            },
            pending_questions=len(pending),
        )
        write_world_artifact(w, ARTIFACT, "flat_then_overrun")
    finally:
        w.stop()
