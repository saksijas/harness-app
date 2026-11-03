"""050 Task 2, E2E worlds 3 (the card) and 7 (spec 2026-11-03-048-050 §8):
a failed manual run's card names the error in plain words, the failing
command and its exit code; a stop by the operator, the orchestrator and Core
shows who on the card.

The real daemon (the M4 world) on the fake runtime: the run's Bash call and
its error result arrive as the Claude runtime reports them.

Failure modes, written before the code (AGENTS.md):
1. the card shows the error kind's code, or a model's words;
2. the command or exit code come from another call or run;
3. the operator's stop (the API) reads as Core's, the orchestrator's as the
   operator's, or Core's stop claims someone.
"""

from tests.e2e.m4_harness import World, write_world_artifact

ARTIFACT = "task_situation"


def card(w, task_id):
    r = w.api("GET", f"/api/tasks/{task_id}/situation")
    assert r.status_code == 200, r.text
    return r.json()


def started(w, title):
    task = w.call(w.core.create_task, title, "app")
    run = w.call(w.manager.start_task, task.id)
    assert run is not None
    return task.id, run.id


def test_failed_manual_run_card(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        tid, rid = started(w, "Fix login")
        fake = w.fake("claude")
        w.call(fake.open_tool, rid, "tu_1", "Bash", {"command": "uv run pytest -q"})
        w.call(fake.close_tool, rid, "tu_1", True,
               "FAILED tests/test_login.py::test_ok\nExit code 1")  # fmt: skip
        # the first crash is retried by itself (run_recovery); the second asks
        w.call(w.manager.failed, rid, "crash", "the CLI exited with 1")
        w.call(w.manager.failed, rid, "crash", "the CLI exited with 1")
        got = card(w, tid)
        why = got["why_stopped"]
        assert why["kind"] == "failed"
        assert why["text"].startswith("Failed: the agent process crashed")
        assert why["command"] == "uv run pytest -q" and why["exit_code"] == 1
        assert got["subject_run_id"] == rid
        w.record("1 a failed manual run's card", text=why["text"],
                 command=why["command"], exit_code=why["exit_code"],
                 doing_now=got["doing_now"])  # fmt: skip
        write_world_artifact(w, ARTIFACT, "failed_manual_run")
    finally:
        w.stop()


def test_who_stopped_it(tmp_path, monkeypatch):
    from switchboard.orchestrator.tools import OrchestratorTools
    from tests.workflow_fixtures import user_wake_context

    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a, ra = started(w, "Stopped by the operator")
        assert w.api("POST", f"/api/runs/{ra}/stop").status_code == 200

        async def send(*_a, **_k):
            return None

        b, rb = started(w, "Stopped by the orchestrator")
        tools = OrchestratorTools(w.manager, send, wake=user_wake_context())
        w.call(tools.stop_run, {"run_id": rb})

        c, rc = started(w, "Stopped by Core")
        w.call(w.manager.stop, rc)
        seen = {t: card(w, t)["why_stopped"] for t in (a, b, c)}
        assert [seen[t]["by"] for t in (a, b, c)] == [
            "operator",
            "orchestrator",
            "core",
        ]
        assert seen[a]["text"] == "Stopped by you"
        assert seen[b]["text"] == "Stopped by the orchestrator"
        assert seen[c]["text"] == "Stopped by Switchboard"
        w.record("1 three stops, three names",
                 texts=[seen[t]["text"] for t in (a, b, c)])  # fmt: skip
        write_world_artifact(w, ARTIFACT, "who_stopped_it")
    finally:
        w.stop()
