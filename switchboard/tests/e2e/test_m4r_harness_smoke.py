"""M4R Task 15: the M4R harness end to end, before any scenario.

Failure modes pinned (the harness's own, see m4r_harness's docstring):
(1) the daemon's tick runs on wall time: a verdict, a heartbeat row or a
    pump happens while the test is not ticking;
(2) `tick(1)` does not run the real loop once per 30 s step (two iterations
    for one minute), or does not advance the clock by exactly that minute;
(3) a FakeRuntime run that opens and closes a tool is judged anything
    (`tool_hung`, `silent`) one minute later;
(4) the process probe is the host's instead of the scripted one, or runs
    on the event-loop thread;
(5) the tool's open and close do not reach the heartbeat (no open tool
    while it is open; one left open after the close);
(6) the artifact drifts between two runs (pids, times, ids).
"""

import threading
import time
from datetime import timedelta

from tests.e2e.m4r_harness import M4RWorld

TITLE = "Smoke the M4R harness"


def test_m4r_harness_smoke(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        r = w.api(
            "POST", "/api/tasks", json={"title": TITLE, "repo": "app", "start": True}
        )
        assert r.status_code == 201, r.text
        task = r.json()
        run = w.wait(
            lambda: (
                (got := w.api("GET", f"/api/tasks/{task['id']}").json()["runs"])
                and got[0]
            ),
            "the manual run",
        )
        assert run["status"] == "running"
        # (1) no tick on wall time: nothing judged, no heartbeat row.
        time.sleep(0.3)
        assert w.verdict_log == [] and w.heartbeat(run) is None
        assert w.gate is not None and w.gate.parked == 1

        a = w.agents
        a.pid(run, 4242)
        w.probe.advancing(4242, per_minute=5)
        a.open_tool(run, "tool-1", "Bash", {"command": "pytest -q"})
        state = w.call(w.manager.heartbeat.state, run["id"])
        assert list(state.open_tools) == ["tool-1"]  # (5)
        start = w.clock.now
        got = w.tick(minutes=1)
        assert got == []  # (3)
        assert w.clock.now - start == timedelta(minutes=1)
        assert w.gate.parked == 3 and len(w.verdict_log) == 2  # (2)
        hb_open = w.heartbeat(run)
        a.close_tool(run, "tool-1")
        assert w.tick(minutes=1) == []  # (3)
        hb_closed = w.heartbeat(run)
        # (4) the scripted probe, read off the loop's thread
        assert w.probe.readings and threading.get_ident() not in w.probe.threads
        assert hb_closed["open_tools"] == []  # (5)
        w.record(
            "a manual run opens and closes a tool across two minutes",
            run_status=run["status"],
            verdicts=[got for _, got in w.verdict_log],
            iterations=w.gate.parked - 1,
            open_tools_while_open=[t["name"] for t in hb_open["open_tools"]],
            open_tools_after_close=hb_closed["open_tools"],
            recent_tools=hb_closed["recent_tools"],
            cpu_readings=[
                [round((at - start).total_seconds()), value]
                for at, _, value in w.probe.readings
            ],
            pid_recorded=hb_closed["pid"] == 4242,
            git_probe=hb_closed["git_probe"],
        )
        w.write_artifact("m4r_harness_smoke")  # (6)
    finally:
        w.stop()
