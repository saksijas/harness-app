"""050 Task 6, E2E worlds 3 and 4 (spec 2026-11-03-048-050 §8): Retry.

World 3: a failed manual run's card names the error, the command and its
exit code; Retry answers the failure question and the run resumes the same
session. World 4: a failed composed agent's Retry spawns one new agent on
the old agent's branch with Core's failure note; the fourth Retry is
refused.

The real daemon on the fake runtime (the M4 world; the compose world for
4). Failure modes, written before the code (AGENTS.md):
1. Retry opens a new run or a new session for a manual failure;
2. a respawned agent starts from fresh main, or without the failure note,
   or two agents start for one press;
3. a fourth Retry runs, or its refusal does not say why.
"""

import json

from switchboard.compose import records
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import World, write_world_artifact

ARTIFACT = "task_retry"


def card(w, task_id):
    r = w.api("GET", f"/api/tasks/{task_id}/situation")
    assert r.status_code == 200, r.text
    return r.json()


def test_failed_manual_run_retry(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        task = w.call(w.core.create_task, "Fix login", "app")
        run = w.call(w.manager.start_task, task.id)
        fake = w.fake("claude")
        w.call(fake.open_tool, run.id, "tu_1", "Bash", {"command": "uv run pytest -q"})
        w.call(fake.close_tool, run.id, "tu_1", True, "1 failed\nExit code 1")
        for _ in range(2):  # the first crash is retried by itself
            w.call(w.manager.failed, run.id, "crash", "the CLI exited with 1")
        got = card(w, task.id)
        assert got["why_stopped"]["exit_code"] == 1
        assert {a["name"]: a["enabled"] for a in got["actions"]}["retry"] is True
        resumed = len(fake.resumed)
        r = w.api("POST", f"/api/tasks/{task.id}/retry")
        assert r.status_code == 200, r.text
        assert r.json()["how"] == "answered"
        spec, prompt = fake.resumed[resumed]
        assert spec.run_id == run.id
        assert prompt.startswith("The previous attempt failed (crash")
        assert w.call(w.core.get_run, run.id).status == "running"
        assert len(w.call(w.core.list_runs, task_id=task.id)) == 1
        assert card(w, task.id)["why_stopped"] is None
        w.record("1 Retry answered the failure; the same run resumed its session",
                 how=r.json()["how"], runs=1,
                 prompt=prompt.split(".")[0])  # fmt: skip
        write_world_artifact(w, ARTIFACT, "failed_manual_run_retry")
    finally:
        w.stop()


def fail_agent(w, agent):
    run_id = w.agent(agent).run_id
    for _ in range(2):  # the first crash is retried by itself
        if w.agent(agent).state in records.ENDED_STATES:
            break
        w.call(w.manager.failed, run_id, "crash", "the CLI exited with 1")
    w.wait(lambda: w.agent(agent).state in records.ENDED_STATES, f"{agent} ended")


def test_failed_composed_agent_retry(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.start()
    # usage-limit recovery Task 3: revives off, so the second crash is the
    # end (with them on it is revived: test_compose_revive)
    w.config.settings.compose.max_revives = 0
    # end usage-limit recovery Task 3
    try:
        t, agent = w.composed_with_build_agent(w.agents)
        head = w.agents.commit(agent, {"login.py": "def login(): ...\n"})
        fake = w.fake("claude")
        rid = w.agent(agent).run_id
        w.call(fake.open_tool, rid, "tu_1", "Bash", {"command": "pytest"})
        w.call(fake.close_tool, rid, "tu_1", True, "Exit code 1")
        fail_agent(w, agent)
        why = card(w, t)["why_stopped"]
        assert why["text"].startswith(f"Failed at agent {agent} (build)")

        r = w.api("POST", f"/api/tasks/{t}/retry")
        assert r.status_code == 200, r.text
        new = r.json()["agent_id"]
        assert r.json()["of"] == agent and new != agent
        row = w.agent(new)
        assert (row.capability, row.runtime) == ("build", "claude")
        assert row.checkout_ref == head  # the old agent's branch tip
        brief = w.call(w.core.get_task, new).body
        assert brief.startswith(f"build for {t}")
        assert f"[Core] The previous agent ({agent}) failed: Failed at agent" in brief
        assert "`pytest` exited 1" in brief
        assert len(w.call(records.agents, w.core, t)) == 2  # one new agent
        w.record("1 Retry respawned the failed agent on its branch",
                 capability=row.capability, from_old_branch=row.checkout_ref == head,
                 note="[Core] The previous agent" in brief)  # fmt: skip

        # two more Retries, then the fourth is refused
        last = new
        for _ in range(2):
            fail_agent(w, last)
            r = w.api("POST", f"/api/tasks/{t}/retry")
            assert r.status_code == 200, r.text
            last = r.json()["agent_id"]
        fail_agent(w, last)
        r = w.api("POST", f"/api/tasks/{t}/retry")
        assert r.status_code == 409, r.text
        assert r.json()["detail"] == "3 retries used: start over or ask in Chat"
        acts = {a["name"]: a for a in card(w, t)["actions"]}
        assert acts["retry"]["enabled"] is False
        w.record("2 the fourth Retry is refused",
                 status=r.status_code, detail=r.json()["detail"],
                 agents=len(w.call(records.agents, w.core, t)))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "failed_composed_agent_retry")
    finally:
        w.stop()


def test_artifact_is_json():
    from tests.e2e.m4_harness import ARTIFACTS

    path = ARTIFACTS / f"{ARTIFACT}.e2e.json"
    assert set(json.loads(path.read_text())["worlds"]) == {
        "failed_manual_run_retry", "failed_composed_agent_retry",
    }  # fmt: skip
