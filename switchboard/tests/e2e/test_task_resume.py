"""050 Task 6, E2E world 5 (spec 2026-11-03-048-050 §8): a stopped manual
run's Resume creates a new run that resumes the old session; a resume the
runtime refuses falls back to the restated prompt.

The real daemon (the M4 world) on the fake runtime. Failure modes, written
before the code (AGENTS.md):
1. the stopped run itself is reopened, or no new run is made;
2. the new run starts a fresh session although the old one could resume;
3. a refused resume leaves the new run failed (it must start fresh with the
   task restated and the old transcript tail).
"""

from switchboard.core import transcript
from tests.e2e.m4_harness import World, write_world_artifact

ARTIFACT = "task_resume"


def stopped_task(w, title):
    task = w.call(w.core.create_task, title, "app")
    run = w.call(w.manager.start_task, task.id)
    w.call(transcript.append, w.core, run.id, "assistant",
           transcript.text_body("Edited core/login.py"))  # fmt: skip
    assert w.api("POST", f"/api/runs/{run.id}/stop").status_code == 200
    return task.id, run.id


def test_resume_a_stopped_run(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        fake = w.fake("claude")
        tid, rid = stopped_task(w, "Fix login")
        card = w.api("GET", f"/api/tasks/{tid}/situation").json()
        assert card["why_stopped"]["text"] == "Stopped by you"
        assert {a["name"]: a["enabled"] for a in card["actions"]}["resume"] is True
        r = w.api("POST", f"/api/tasks/{tid}/resume")
        assert r.status_code == 200, r.text
        new = w.call(w.core.get_run, r.json()["run_id"])
        assert new.id != rid and new.task_id == tid
        spec, prompt = fake.resumed[-1]
        assert spec.run_id == new.id and new.session_id == f"sess-{rid}"
        assert prompt.startswith("You were stopped; continue from where you were.")
        w.record("1 Resume made a new run on the old session",
                 how=r.json()["how"], same_session=new.session_id == f"sess-{rid}",
                 prompt=prompt.split("\n")[0])  # fmt: skip

        # a resume the runtime refuses: a fresh session, restated
        tid2, _rid2 = stopped_task(w, "Fix signup")

        async def refuse(spec, prompt):
            raise RuntimeError("No conversation found with session ID")

        monkeypatch.setattr(fake, "resume", refuse)
        r = w.api("POST", f"/api/tasks/{tid2}/resume")
        assert r.status_code == 200, r.text
        new2 = w.call(w.core.get_run, r.json()["run_id"])
        assert new2.status == "running"
        spec, prompt = fake.started[-1]
        assert spec.run_id == new2.id
        assert "# Task: Fix signup" in prompt
        assert "You were stopped; continue from where you were." in prompt
        assert "Edited core/login.py" in prompt
        w.record("2 a refused resume fell back to the restated prompt",
                 fresh_session=new2.session_id == f"sess-{new2.id}",
                 restated="# Task: Fix signup" in prompt,
                 tail="Edited core/login.py" in prompt)  # fmt: skip
        write_world_artifact(w, ARTIFACT, "resume_stopped_run")
    finally:
        w.stop()
