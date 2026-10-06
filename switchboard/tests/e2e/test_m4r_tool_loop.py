"""M4R Task 15, scenario 3: tool loop and no progress (spec §15 row 3; R1,
R4, F5, F6).

Build runs on the Claude fake (FakeRuntime), driven by the test on the
scripted clock through the real tick. The loop world sends tool calls every
30 s in variants that are not loops (three distinct reads, the same read
broken by an agent message, broken by a worktree change), then one that is
(the same read 12 times); its restart loops on two alternating actions. The
no-progress world calls a different tool every minute and writes only under
`.switchboard/`; its restart has a 30-minute command (CPU advancing) inside
the window.

Ways it can fail, written before the test:
1. calls that are not a loop are judged `tool_loop`: three distinct reads
   cycling, the same read broken by an agent message, or broken by a
   worktree change (the window must start over at either);
2. the loop is judged before its window is full (11 identical calls) or not
   at the 12th;
3. two alternating actions (2 distinct, `loop_distinct_max`) are not a loop;
4. writes under `.switchboard/` count as worktree changes, so a run that
   only writes its output file never reaches `no_progress`; or it is judged
   before 45 agent-minutes;
5. the tool calls in between reset the no-progress clock (they are output,
   not worktree changes) or make the run a loop;
6. an open tool's minutes count as agent time (`no_progress` at 45 wall
   minutes instead of 75), or the run is `silent` or `tool_hung` while its
   command runs with the CPU advancing;
7. the stall policy on top: the first stall does not restart the step, the
   second does not ask exactly one question with Continue first and the
   "say what to do differently" sentence.
"""

from pathlib import Path

from switchboard.activity import summarize_tool
from tests.e2e.m4_harness import open_run, to_build, write_world_artifact
from tests.e2e.m4r_harness import M4RWorld, spans

ARTIFACT = "m4r_tool_loop"
QUEUE = "core/queue.py"
PID = 5151

Item = tuple  # ("call", tool, input) | ("say", text) | ("change", path, text)


def read(path: str) -> Item:
    return ("call", "Read", {"file_path": path})


def bash(command: str) -> Item:
    return ("call", "Bash", {"command": command})


def say(text: str) -> Item:
    return ("say", text)


def _label(item: Item) -> str:
    if item[0] == "call":
        return f"{item[1]} {summarize_tool(item[1], item[2])}"
    return {"say": "agent message", "change": "worktree change"}[item[0]]


def _rle(labels: list[str]) -> list[list]:
    """A call sequence's fingerprint: [label, times in a row]."""
    out: list[list] = []
    for label in labels:
        if out and out[-1][0] == label:
            out[-1][1] += 1
        else:
            out.append([label, 1])
    return out


def _window(w: M4RWorld, run: dict) -> list[str]:
    """The heartbeat's loop window now: the run's last `loop_window` tool
    calls since it (re)entered running, as (tool, summary) labels."""
    state = w.call(w.manager.heartbeat.state, run["id"])
    size = w.config.settings.heartbeat.loop_window
    calls = [c for c in state.recent if c.at >= state.entered_at][-size:]
    return [f"{c.tool} {c.summary}" for c in calls]


def _drive(w: M4RWorld, run: dict, name: str, script: list[Item]) -> dict:
    """Each item, then one 30 s tick (a worktree change: one minute, so the
    git probe sees it). The window is read before the last item's tick. The
    variant's fingerprints and its verdict (with the tool calls made when
    it came)."""
    ws = w.agents.workspace(run)
    calls, verdict, window = 0, None, []
    for i, item in enumerate(script, 1):
        if item[0] == "call":
            w.agents.use_tool(run, item[1], item[2])
            calls += 1
        elif item[0] == "say":
            w.agents.say(run, item[1])
        else:
            (ws / item[1]).parent.mkdir(parents=True, exist_ok=True)
            (ws / item[1]).write_text(item[2])
        if i == len(script):
            window = _window(w, run)
        got = w.tick(minutes=1) if item[0] == "change" else w.tick(seconds=30)
        if got:
            assert i == len(script), f"{name}: a verdict at item {i}: {got}"
            assert [v[0] for v in got] == [run["id"]], got
            verdict = got[0][1]
    return {
        "variant": name,
        "sent": _rle([_label(x) for x in script]),
        "window": _rle(window),
        "distinct_in_window": len(set(window)),
        "verdict": verdict or "none",
        "tool_calls_when_judged": calls if verdict else None,
    }


def _question(q: dict) -> dict:
    body = q["body"]
    return {
        "kind": q["kind"],
        "error_kind": body["error_kind"],
        "actions": body["actions"],
        "recommended": body["recommended"],
        "labels": body["labels"],
        "sentence": body["unblock"]["sentence"],
        "stall": {k: body["stall"][k] for k in ("seq", "cause", "previous")},
    }


def test_m4r_tool_loop(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = w.agents, set()
        _, brun = to_build(w, a, seen)
        task_id = w.workflow()["task_id"]
        w.mark()
        variants = []

        # 1. (1) not loops: three distinct reads; the same read broken by an
        # agent message; the same read broken by a worktree change
        cycle = [read(QUEUE), read("tests/test_queue.py"), read("README.md")]
        variants.append(
            _drive(
                w, brun, "three reads cycling", [say("Reading the code."), *cycle * 4]
            )
        )
        variants.append(
            _drive(
                w,
                brun,
                "the same read, an agent message between",
                [
                    say("Checking the route."),
                    *[read(QUEUE)] * 6,
                    say("Still checking."),
                    *[read(QUEUE)] * 6,
                ],
            )
        )
        variants.append(
            _drive(
                w,
                brun,
                "the same read, a worktree change between",
                [
                    say("Checking again."),
                    *[read(QUEUE)] * 6,
                    ("change", "notes/route.md", "409 for locked\n"),
                    *[read(QUEUE)] * 6,
                ],
            )
        )
        assert [v["verdict"] for v in variants] == ["none"] * 3, variants
        assert [v["distinct_in_window"] for v in variants] == [3, 1, 1]
        assert [sum(n for _, n in v["window"]) for v in variants] == [12, 6, 6]

        # 2. (2) the same read 12 times: judged at the 12th call, not before
        loop = _drive(
            w,
            brun,
            "the same read 12 times",
            [say("Reading once more."), *[read(QUEUE)] * 12],
        )
        variants.append(loop)
        assert (loop["verdict"], loop["tool_calls_when_judged"]) == ("tool_loop", 12)
        assert loop["window"] == [[f"Read {QUEUE}", 12]]
        # (7) the first stall restarts the step
        [row1] = w.stall_rows()
        assert (row1["cause"], row1["outcome"]) == ("tool_loop", "restarted")
        rstep, rrun = open_run(w, "build", seen)
        assert rstep["purpose"] == "restart"

        # 3. (3) the restart alternates two actions: a loop of 2 distinct
        alternate = [read(QUEUE), bash("python -m pytest -q tests/test_queue.py")] * 6
        two = _drive(w, rrun, "two actions alternating, 6 times each", alternate)
        variants.append(two)
        assert (two["verdict"], two["distinct_in_window"]) == ("tool_loop", 2)
        rows = w.stall_rows()
        assert [(r["seq"], r["cause"], r["outcome"]) for r in rows] == [
            (1, "tool_loop", "restarted"),
            (2, "tool_loop", "asked"),
        ]
        # (7) one question, Continue first, asked once
        q = w.question()
        assert q is not None
        facts = _question(q)
        assert facts["actions"] == ["retry_step", "manual", "cancel"]
        # M4R final fix P (deliberate change, P6): Telegram cannot take a note.
        assert facts["sentence"] == "Open Details to add a note for the restart."
        assert w.tick(minutes=30) == []
        pending = [x for x in w.questions_for(task_id) if x["status"] == "pending"]
        assert [x["id"] for x in pending] == [q["id"]]
        w.record(
            "tool calls per variant: only a full window of at most 2 actions loops",
            variants=variants,
            loop_window=w.config.settings.heartbeat.loop_window,
            loop_distinct_max=w.config.settings.heartbeat.loop_distinct_max,
            stalls=[
                [r["seq"], r["cause"], r["outcome"], r["recommended"], r["detail"]]
                for r in rows
            ],
            restart_step=[rstep["purpose"], rstep["input"]["restart"]["cause"]],
            question=facts,
            pending_questions=len(pending),
            minutes=w.minutes(),
        )
        write_world_artifact(w, ARTIFACT, "loop")
    finally:
        w.stop()


def _working(w: M4RWorld, run: dict, minute: int) -> None:
    """One minute of busy work that changes nothing: a different command,
    and a note written under `.switchboard/` (the run's own output dir)."""
    w.agents.use_tool(run, "Bash", {"command": f"python -m pytest -q -k case{minute}"})
    w.agents.write(run, "progress.md", f"minute {minute}: still investigating\n")


def _agent_minutes(w: M4RWorld, run: dict) -> float:
    state = w.call(w.manager.heartbeat.state, run["id"])
    return round(state.agent_seconds_since_git / 60, 1)


def test_m4r_no_progress_counts_agent_time_only(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = w.agents, set()
        _, brun = to_build(w, a, seen)
        task_id = w.workflow()["task_id"]

        # 1. (4, 5) a call and a .switchboard/ write every minute: no
        # progress at 45 agent-minutes, never before
        w.mark()
        marks = w.watch(50, minutes=1, act=lambda m: _working(w, brun, m))
        assert spans(marks) == [[1, 44, "none"], [45, 45, "no_progress"]], marks
        ws = a.workspace(brun)
        written = sorted(
            str(p.relative_to(ws)).split("/", 1)[0]
            for p in Path(ws).rglob("progress.md")
        )
        assert written == [".switchboard"]
        [row1] = w.stall_rows()
        assert (row1["cause"], row1["outcome"]) == ("no_progress", "restarted")
        assert row1["evidence"]["git_probe"] == "ok"
        hb1 = w.heartbeat(brun)
        w.record(
            "a call and a .switchboard/ write every minute: no_progress at 45",
            verdict_per_minute=spans(marks),
            writes_under=written,
            tool_calls=len(marks),
            distinct_calls=len({t["summary"] for t in hb1["recent_tools"]}),
            stall=[row1["seq"], row1["cause"], row1["outcome"], row1["detail"]],
            evidence={
                k: row1["evidence"][k]
                for k in ("git_probe", "agent_minutes_since_git", "open_tools")
            },
        )

        # 2. (6) the restart: 10 busy minutes, a 30-minute command (CPU
        # advancing) not counted, then busy again: no_progress at 75
        rstep, rrun = open_run(w, "build", seen)
        assert rstep["purpose"] == "restart"
        w.mark()
        checkpoints: list[list] = []
        a.pid(rrun, PID)
        w.probe.advancing(PID, per_minute=30)

        def act(m: int) -> None:
            if m in (11, 41, 75):
                checkpoints.append([m - 1, _agent_minutes(w, rrun)])
            if m == 11:
                a.open_tool(rrun, "suite", "Bash", {"command": "make test-all"})
            elif m == 41:
                a.close_tool(rrun, "suite")
            if m <= 10 or m > 41:
                _working(w, rrun, m)

        marks = w.watch(80, minutes=1, act=act)
        assert spans(marks) == [[1, 74, "none"], [75, 75, "no_progress"]], marks
        assert checkpoints == [[10, 10.0], [40, 10.0], [74, 44.0]]
        rows = w.stall_rows()
        assert [(r["seq"], r["cause"], r["outcome"]) for r in rows] == [
            (1, "no_progress", "restarted"),
            (2, "no_progress", "asked"),
        ]
        # (7) one question, Continue first, asked once
        q = w.question()
        assert q is not None
        facts = _question(q)
        assert facts["actions"] == ["retry_step", "manual", "cancel"]
        # M4R final fix P (deliberate change, P6): Telegram cannot take a note.
        assert facts["sentence"] == "Open Details to add a note for the restart."
        assert w.tick(minutes=30) == []
        pending = [x for x in w.questions_for(task_id) if x["status"] == "pending"]
        assert [x["id"] for x in pending] == [q["id"]]
        cpu = [r for r in w.probe.readings if r[1] == PID]
        w.record(
            "the restart: a 30-minute command inside the window is not agent time",
            verdict_per_minute=spans(marks),
            open_tool_minutes=[10, 40],
            agent_minutes_at=checkpoints,
            cpu_readings_while_open=len(cpu),
            cpu_advanced=cpu[-1][2] > cpu[0][2],
            stalls=[
                [r["seq"], r["cause"], r["outcome"], r["recommended"], r["detail"]]
                for r in rows
            ],
            question=facts,
            pending_questions=len(pending),
        )
        write_world_artifact(w, ARTIFACT, "no_progress")
    finally:
        w.stop()
