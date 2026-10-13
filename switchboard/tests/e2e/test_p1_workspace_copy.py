"""P1 Task 3 (roadmap 018 W3 + W5): the operator's copy-list and serial repos.

Ways it can fail, written before the code:
1. an entry of `workspace.copy` that is absolute, has `..` or names .git is
   accepted at config load, or the error does not name the entry;
2. a copy-list file is not in the build worktree when `after_create` runs
   (the hook reads it), or loses its file mode;
3. a symlink entry (followed to /tmp) or a missing entry copies anything, or
   one bad entry lets the good ones through (nothing may be copied), or the
   question does not name the entry and the reason;
4. the repo's own `.worktreeinclude` widens the list;
5. a retry after a refused copy fails because the good entries were copied
   the first time, or a later step of the same worktree copies again;
6. a `serial` repo admits a second delivery while one is open, names the
   open delivery with the task's raw title, or still refuses after the open
   one is delivered; a `parallel` repo (the default) refuses nothing.
"""

import os

import pytest
from pydantic import ValidationError

from switchboard.config import load_config
from tests.e2e.m4_harness import (
    Agents,
    admit_to_review,
    open_run,
    to_build,
    write_world_artifact,
)
from tests.e2e.m4r_harness import M4RWorld

ARTIFACT = "p1_workspace_copy"
# The dump goes under .switchboard/ (ignored scratch), not the worktree root.
HOOK = {
    "name": "seen",
    "phase": "after_create",
    "run": [
        "sh",
        "-c",
        "cat .env.test > .switchboard/seen-env;"
        " ls -l .env.test | cut -c1-10 >> .switchboard/seen-env",
    ],
}


def _repo_file(w: M4RWorld, rel: str, text: str, mode: int = 0o640) -> None:
    path = w.repo_path / rel
    path.write_text(text)
    path.chmod(mode)


def test_copy_list_copies_ignored_file(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    _repo_file(w, ".env.test", "DB=local\n", 0o640)
    w.edit_repo(workspace={"copy": [".env.test"]}, hooks=[HOOK])
    w.start()
    try:
        w.admit("Queue answers 409", "Make POST /queue answer 409.")
        w.wait(lambda: w.step("plan", "running"), "the plan run")

        a, seen = Agents(w), set()
        _, prun = open_run(w, "plan", seen)
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        open_run(w, "build", seen)
        # the hook read the copy: the file was there before after_create ran
        seen_env = w.read_worktree(".switchboard/seen-env")
        assert seen_env.splitlines()[0] == "DB=local"
        assert seen_env.splitlines()[1] == "-rw-r-----"  # the mode was kept
        task_id = w.workflow()["task_id"]
        events = [
            e["entries"]
            for e in w.call(w.core.events_for, "task", task_id)
            if e["kind"] == "workspace.copied"
        ]
        assert events == [[".env.test"]]
        w.record(
            "1 an ignored file is in the worktree before after_create",
            hook_saw=seen_env.splitlines(),
            copied_events=events,
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "copy")


@pytest.mark.parametrize("bad", ["../x", "/etc/hosts", ".git/config", ""])
def test_copy_list_rejects_escape_at_config_load(tmp_path, monkeypatch, bad):
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_repo(workspace={"copy": [bad]})
    with pytest.raises(ValidationError) as err:
        load_config(w.cfg)
    errors = err.value.errors()
    assert len(errors) == 1 and errors[0]["loc"][-2:] == ("workspace", "copy")
    assert repr(bad) in errors[0]["msg"]
    w.record("1 refused at config load", entry=bad, message=errors[0]["msg"])
    write_world_artifact(w, ARTIFACT, f"config_{bad.replace('/', '_') or 'empty'}")


def _first_failure(w: M4RWorld) -> dict:

    a, seen = Agents(w), set()
    w.admit("Queue answers 409", "Make POST /queue answer 409.")
    _, prun = open_run(w, "plan", seen)
    a.plan(prun)
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    return w.wait(
        lambda: (q := w.question()) and q["body"].get("error_kind") and q,
        "the start_failed question",
        60,
    )


@pytest.mark.parametrize("bad", ["link-out", "missing.env"])
def test_copy_list_rejects_runtime_failures(tmp_path, monkeypatch, bad):
    w = M4RWorld(tmp_path, monkeypatch)
    _repo_file(w, ".env.test", "DB=local\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, w.repo_path / "link-out")
    w.edit_repo(workspace={"copy": [".env.test", bad]})
    w.start()
    try:
        q = _first_failure(w)
        assert q["body"]["error_kind"] == "start_failed"
        detail = q["body"]["detail"]
        assert repr(bad) in detail
        task_id = w.workflow()["task_id"]
        # nothing was copied: the good entry is not there either
        wt = w.worktree_of(task_id)
        assert not (wt / ".env.test").exists()
        w.record(
            f"2 {bad}: the build does not start, the question names entry + reason",
            error_kind=q["body"]["error_kind"],
            detail=detail,
            copied_events=[
                e
                for e in w.call(w.core.events_for, "task", task_id)
                if e["kind"] == "workspace.copied"
            ],
        )
        # fixed (the entry dropped), a retry copies the good entry once
        w.stop()
        w.edit_repo(workspace={"copy": [".env.test"]})
        w.start()
        retry = w.answer(q["id"], {"action": "retry_step"})
        assert retry.status_code == 200, retry.text
        w.wait(lambda: (wt / ".env.test").exists(), "the copy after the retry", 60)
        assert (wt / ".env.test").read_text() == "DB=local\n"
        w.record("3 a retry after the fix copies", copied=True)
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, f"runtime_{bad}")


def test_repo_worktreeinclude_ignored(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    _repo_file(w, ".env.secret", "TOKEN=1\n")
    _repo_file(w, ".env.test", "DB=local\n")
    (w.repo_path / ".worktreeinclude").write_text(".env.secret\n")
    w.edit_repo(workspace={"copy": [".env.test"]})
    w.start()
    try:
        a, seen = Agents(w), set()
        to_build(w, a, seen)
        wt = w.worktree_of(w.workflow()["task_id"])
        assert (wt / ".env.test").exists()
        assert not (wt / ".env.secret").exists()
        w.record(
            "1 .worktreeinclude is not read",
            copied=sorted(p.name for p in wt.glob(".env*")),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "worktreeinclude")


def _start(w: M4RWorld, title: str) -> object:
    return w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": "app", "mode": "deliver", "start": True},
    )


def test_serial_repo_admits_one(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_repo(concurrency="serial")
    w.start()
    w.call(setattr, w.engine, "busy_retry_seconds", 0.2)
    try:
        first = admit_to_review(w, w.agents, "Queue answers 409")
        held = _start(w, "Second one")
        assert held.status_code == 201, held.text  # admitted, then held
        second = held.json()["id"]
        w.settle()
        reason = "repo app is serial; delivery Queue answers 409 is open"
        wf2 = w.rows("SELECT id FROM workflows WHERE task_id = ?", second)[0]["id"]
        w.wait(
            lambda: w.call(w.engine.waiting_reason, wf2) == reason,
            "the held reason",
        )
        assert (
            w.rows("SELECT COUNT(*) AS n FROM runs WHERE task_id = ?", second)[0]["n"]
            == 0
        )
        w.record("1 the second is held with the reason", reason=reason)

        w.agents.review(first["review_run"], verdict="approved")
        w.agents.finish(first["review_run"])
        w.wait(
            lambda: (
                w.rows("SELECT status FROM workflows ORDER BY admitted_at")[0]["status"]
                == "delivered"
            ),
            "the first delivered",
            60,
        )
        started = w.wait(
            lambda: w.rows(
                "SELECT 1 FROM runs WHERE task_id = ? AND role = 'plan'", second
            ),
            "the second starting by itself",
            30,
        )
        assert started
        w.record("2 the second starts by itself once the first is delivered")
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "serial")


def test_manual_run_copy_and_retry(tmp_path, monkeypatch):
    """A manual run's new worktree gets the copy-list; when the copy fails
    the run does not start, and the retry copies (the worktree exists by
    then, so the copy must not depend on the worktree being new)."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_repo(workspace={"copy": [".env.test"]})
    w.start()
    try:
        r = w.api(
            "POST", "/api/tasks", json={"title": "Manual", "repo": "app", "start": True}
        )
        assert r.status_code == 409, r.text
        assert "'.env.test'" in r.json()["detail"]
        tid = w.rows("SELECT id FROM tasks WHERE title = 'Manual'")[0]["id"]
        assert w.rows("SELECT 1 FROM events WHERE kind = 'workspace.copy_failed'")
        assert (
            w.rows("SELECT COUNT(*) AS n FROM runs WHERE task_id = ?", tid)[0]["n"] == 0
        )
        _repo_file(w, ".env.test", "DB=local\n")
        q = w.api("POST", f"/api/tasks/{tid}/queue")
        assert q.status_code == 200, q.text
        w.wait(
            lambda: w.rows("SELECT 1 FROM runs WHERE task_id = ?", tid), "the run", 30
        )
        assert w.read_worktree(".env.test", tid) == "DB=local\n"
        events = [
            e["kind"]
            for e in w.call(w.core.events_for, "task", tid)
            if e["kind"].startswith("workspace.copy")
        ]
        w.record("1 failed copy, then a retry copies", events=events)
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "manual")


def test_parallel_repo_is_the_default(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        admit_to_review(w, w.agents, "Queue answers 409")
        other = _start(w, "Second one")
        assert other.status_code == 201, other.text
        w.record("1 a parallel repo refuses nothing", status=other.status_code)
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "parallel")
