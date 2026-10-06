"""M5 Task 10: the M5 E2E harness's own regression test, before any M5
scenario (the harness is `m5_harness.py`, the artifact rules `conftest.py`).

Failure modes:
1. `World(executor="langgraph")` does not boot (the startup acceptance fails,
   the executor is not LangGraph, a delivery never reaches the plan gate) or
   leaves no graph thread: a harness that quietly runs Python would make
   every M5 scenario pass for nothing;
2. an M5 run reaches a non-loopback address (the graph, its saver or a
   library under them calling out) and nothing says so: the guard records
   nothing during a delivery, refuses a deliberate connection (`connect`,
   `connect_ex` and `create_connection`), and lets loopback and AF_UNIX
   through;
3. a crash arm fires more than once, never fires, or lets the engine go on
   (a kick runs between the crash and the restart); the restart does not
   reopen the same graph saves file, or the delivery does not continue from
   it to one candidate and one build run;
4. two runs of one scenario differ in the Core artifact or in the graph
   companion (ids, times or a temp path leaking in);
5. `SWITCHBOARD_UPDATE_ARTIFACTS=1` under LangGraph rewrites a committed M4
   artifact instead of comparing it (so an executor difference could be
   "fixed" by regenerating);
6. the M4R and Linear worlds, whose `start` wraps `build`, do not hand the
   saver factory through to it;
7. an arm's hook point does not fire for its own point (R1-R9, R12), or a
   restart after it duplicates an effect: every point ends delivered with one
   run per step attempt, one candidate, one push update, one PR and one
   notice (T13 asserts the restart-point facts one by one; this pins that
   the harness's hooks reach their points).

Artifacts: tests/e2e/artifacts/m5_harness_smoke.e2e.json and its companion
tests/e2e/artifacts/m5_graph/m5_harness_smoke.graph.e2e.json.
"""

import json
import os
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from switchboard.workflow import records
from switchboard.workflow.graph import saves
from tests.e2e import m5_harness as m5
from tests.e2e.m4_harness import (
    ARTIFACTS,
    Agents,
    World,
    commit_build,
)

TITLE = "Smoke the M5 harness"
BODY = "Make POST /queue answer 409 when the task is runtime-locked."
SWITCHBOARD = Path(__file__).resolve().parents[2]


def _candidates(w: World) -> list[list]:
    wf = w.workflow()["id"]
    return [[c.seq, c.status] for c in w.call(records.candidates_of, w.core, wf)]


def _runs(w: World, kind: str) -> int:
    return sum(
        1
        for s in w.steps()
        if s["kind"] == kind and w.run_of(s) is not None  # one row per run
    )


def _graph_threads(w: World) -> int:
    return w.call(
        lambda: w.core.conn.execute("SELECT COUNT(*) FROM graph_threads").fetchone()[0]
    )


def _scenario(tmp: Path, monkeypatch, *, write: bool) -> tuple[list, dict]:
    """One world: boot, the plan gate, an R3 crash, the restart. Returns the
    transcript and the companion (what failure mode 4 compares)."""
    tmp.mkdir()
    guard = m5.install_socket_guard(monkeypatch)
    w = World(tmp, monkeypatch, executor="langgraph")
    arm = m5.arm(w, "R3")
    w.start()
    try:
        a = Agents(w)
        # 1. boot: acceptance passed, the plan gate, one graph thread.
        assert w.executor == "langgraph"
        accepted = w.engine.executor_status["langgraph"]
        assert accepted.passed, accepted.reason
        tid = w.admit(TITLE, BODY)
        plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
        prun = w.wait(lambda: w.run_of(plan), "the plan run row")
        a.plan(prun, criteria=["POST /queue answers 409 for a locked task"])
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert gate["body"]["gate"] == "plan"
        wf = w.workflow()
        thread = w.call(records.graph_thread, w.core, wf["id"])
        assert wf["executor"] == "langgraph" and thread is not None
        assert _graph_threads(w) == 1 and thread.graph == "deliver/1"
        w.record(
            "1 boot and the plan gate",
            task=tid,
            executor=[wf["executor"], wf["executor_version"]],
            acceptance=accepted.passed,
            graph_threads=_graph_threads(w),
            parked_at=thread.position["node"],
            snapshot=w.snapshot(),
        )
        # 2. no outbound connection so far.
        assert guard == []

        # 3. the R3 crash: the build's candidate is frozen, the graph's save
        # of it never lands; no kick runs until the restart.
        r = w.answer(gate["id"], {"action": "approve"})
        assert r.status_code == 200, r.text
        build = w.wait(lambda: w.step("build", "running"), "the build run")
        brun = w.wait(lambda: w.run_of(build), "the build run row")
        head = commit_build(a, brun)
        a.finish(brun)
        w.wait(lambda: m5.crashed(w), "the R3 crash", 60)
        w.settle()
        time.sleep(0.3)  # a live engine would have started the review by now
        assert arm.fired and w.step("review") is None
        assert _candidates(w) == [[1, "frozen"]]
        before = saves.saves_path(w.config.settings)
        inode = before.stat().st_ino
        w.record(
            "3 crash at the save after the candidate",
            head=head,
            crashed=m5.crashed(w),
            candidates=_candidates(w),
            review_step=w.step("review"),
            snapshot=w.snapshot(),
        )

        # the restart reopens the same saves file and goes on.
        w.restart()
        after = saves.saves_path(w.config.settings)
        assert after == before and after.stat().st_ino == inode
        w.wait(lambda: w.step("review", "running"), "the review run", 60)
        assert len(_candidates(w)) == 1 and _runs(w, "build") == 1
        assert m5.crashed(w)  # the arm stays fired (one-shot)
        w.record(
            "4 restart -> the delivery continues",
            same_saves_file=after == before,
            candidates=_candidates(w),
            build_runs=_runs(w, "build"),
            snapshot=w.snapshot(),
        )
        assert guard == []
        if write:
            w.write_artifact("m5_harness_smoke")
            m5.write_companion(w, "m5_harness_smoke")
        return w.transcript.steps, m5.companion(w)
    finally:
        w.stop()


def test_m5_harness_smoke(tmp_path, monkeypatch):
    """(1), (3), (4): boot, the crash arm, the restart; twice, to the byte."""
    first = _scenario(tmp_path / "one", monkeypatch, write=True)
    second = _scenario(tmp_path / "two", monkeypatch, write=False)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    trace = first[1]["trace"]
    assert first[1]["diverged"] == 0 and first[1]["outbound_connections"] == []
    assert trace and trace[0][0] == "__start__", trace


def test_m5_socket_guard(tmp_path, monkeypatch):
    """(2): non-loopback is recorded and refused; loopback and AF_UNIX pass."""
    guard = m5.install_socket_guard(monkeypatch)
    assert m5.install_socket_guard(monkeypatch) is guard  # idempotent
    with pytest.raises(OSError):
        socket.create_connection(("192.0.2.1", 80), timeout=1)
    s = socket.socket()
    with pytest.raises(OSError):
        s.connect(("192.0.2.1", 80))
    with pytest.raises(OSError):
        s.connect_ex(("192.0.2.1", 80))
    s.close()
    with pytest.raises(OSError):
        socket.create_connection(("example.com", 80), timeout=1)  # no DNS first
    assert guard == [
        "AF_INET 192.0.2.1:80",
        "AF_INET 192.0.2.1:80",
        "AF_INET 192.0.2.1:80",
        "example.com:80",
    ]
    guard.clear()  # these attempts were the test's: conftest fails any left over
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        port = srv.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
        with socket.create_connection(("localhost", port), timeout=2):
            pass
    monkeypatch.chdir(tmp_path)
    with socket.socket(socket.AF_UNIX) as srv:
        srv.bind("s.sock")
        srv.listen()
        with socket.socket(socket.AF_UNIX) as cli:
            cli.connect("s.sock")
    assert guard == []


SCRATCH = textwrap.dedent(
    """
    import os
    from pathlib import Path

    from tests.e2e import m4_harness
    from tests.e2e import test_m4_harness_smoke as scenario


    def test_scratch(tmp_path, monkeypatch):
        # conftest dropped the update switch for this (non-M5) module
        assert "SWITCHBOARD_UPDATE_ARTIFACTS" not in os.environ
        monkeypatch.setattr(
            m4_harness, "ARTIFACTS", Path(os.environ["SCRATCH_ARTIFACTS"])
        )
        scenario.test_m4_harness_smoke(tmp_path, monkeypatch)
    """
)


def test_m5_artifact_rule_compares_not_rewrites(tmp_path):
    """(5): under LangGraph the update switch is ignored for a non-M5 test: an
    altered copy of an M4 artifact still fails, and stays as it was."""
    arts = tmp_path / "artifacts"
    arts.mkdir()
    name = "m4_harness_smoke.e2e.json"
    altered = json.loads((ARTIFACTS / name).read_text())
    altered[0]["workflow"]["cycle_cap"] = "ALTERED"
    text = json.dumps(altered, sort_keys=True, indent=2) + "\n"
    (arts / name).write_text(text)
    scratch = tmp_path / "test_scratch_artifact_rule.py"
    scratch.write_text(SCRATCH)
    env = {
        **os.environ,
        "SWITCHBOARD_E2E_EXECUTOR": "langgraph",
        "SWITCHBOARD_UPDATE_ARTIFACTS": "1",
        "SCRATCH_ARTIFACTS": str(arts),
    }
    env.pop("SWITCHBOARD_UPDATE_GRAPH_ARTIFACTS", None)
    done = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            "-p", "tests.e2e.conftest", "-c", str(SWITCHBOARD / "pyproject.toml"),
            "--rootdir", str(SWITCHBOARD), str(scratch),
        ],
        cwd=SWITCHBOARD,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )  # fmt: skip
    out = done.stdout + done.stderr
    assert done.returncode != 0, out
    assert "differs from the committed artifact" in out, out
    assert (arts / name).read_text() == text  # compared, not rewritten


@pytest.mark.parametrize("kind", ["m4r", "m4l"])
def test_m5_subclass_worlds_get_the_saver_factory(tmp_path, monkeypatch, kind):
    """(6): both `start` wrappers hand `saver_factory` through to `build`."""
    if kind == "m4r":
        from tests.e2e.m4r_harness import M4RWorld as Cls
    else:
        from tests.e2e.m4l_harness import LinearWorld as Cls
    w = Cls(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        assert w.engine.saver_factory is not None
        ex = w.engine._executors["langgraph"]
        assert type(ex.store.saver).__name__ == "CrashingSaver"
        assert w.engine.executor_status["langgraph"].passed
        assert w in m5.WORLDS
    finally:
        w.stop()


def test_m5_default_executor_is_python(tmp_path, monkeypatch):
    """The switch's default: with no keyword and no environment the world is
    Python, builds no saver factory and loads no LangGraph."""
    monkeypatch.delenv("SWITCHBOARD_E2E_EXECUTOR", raising=False)
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        assert w.executor == "python" and w.engine.saver_factory is None
        assert "langgraph" not in w.engine._executors
    finally:
        w.stop()


# --- (7) every crash point fires, and the restart goes on from it -------------------

POINTS = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R12")


def _play(w: World, a: Agents) -> None:
    """The operator and the agents, whatever the daemon is doing, until the
    delivery is done: approve the plan gate, and plan, build and review each run
    once. When the arm has fired, the daemon restarts (once) as a dead one
    would."""
    seen: set[str] = set()
    restarted = False
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        if m5.crashed(w) and not restarted:
            w.settle()
            w.restart()
            restarted = True
            continue
        if w.workflow()["status"] == "delivered" and (restarted or not m5.crashed(w)):
            return
        q = w.question()
        if q is not None and q["body"].get("gate") == "plan" and q["id"] not in seen:
            seen.add(q["id"])
            assert w.answer(q["id"], {"action": "approve"}).status_code == 200
        for kind in ("plan", "build", "review"):
            step = w.step(kind, "running")
            run = step and w.run_of(step)
            if run and run["status"] == "running" and run["id"] not in seen:
                seen.add(run["id"])
                if kind == "plan":
                    a.plan(run, criteria=["POST /queue answers 409 for a locked task"])
                elif kind == "build":
                    commit_build(a, run)
                else:
                    a.review(run, verdict="approved")
                a.finish(run)
        time.sleep(0.05)
    raise AssertionError("the delivery did not finish")


@pytest.mark.parametrize("point", POINTS)
def test_m5_every_arm_fires_and_the_restart_goes_on(tmp_path, monkeypatch, point):
    """(7): each point's hook reaches its point, once; after the restart the
    delivery ends with every effect done once."""
    guard = m5.install_socket_guard(monkeypatch)
    w = World(tmp_path, monkeypatch, executor="langgraph")
    arm = m5.arm(w, point)
    m5.enable_reflog(w)
    w.start()
    try:
        w.admit(TITLE, BODY)
        _play(w, Agents(w))
        w.settle()
        w.wait(
            lambda: any(t.startswith("PR opened: ") for t in w.telegram_texts()),
            "the PR opened notice on Telegram",
        )
        w.settle()
        assert arm.fired and m5.crashed(w)
        got = m5.effects(w)
        assert w.workflow()["status"] == "delivered" and len(w.prs()) == 1, got
        assert all(n == 1 for n in got["runs_per_step"].values()), got
        assert len(got["candidates"]) == 1, got
        assert got["remote_updates"] == 1 and got["prs"] == 1, got
        assert [n.split(":")[0] for n in got["notices"]] == ["PR opened"], got
        assert got["hook_runs"] == (2 if point == "R12" else 0), got
        assert got["diverged"] == 0 and guard == [], got
    finally:
        w.stop()
