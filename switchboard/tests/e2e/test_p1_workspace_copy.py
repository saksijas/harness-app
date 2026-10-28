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

031 Task 14: the worktrees are manual runs' (a delivery's build worktree
before; a composed task's agents copy nothing: gap G3). Workspace hooks run
for no task now (G3), so the copy is read in the worktree itself; 6 went
with Deliver's admission (`concurrency: serial` is enforced nowhere: gap G9).
"""

import os

import pytest
from pydantic import ValidationError

from switchboard.config import load_config
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4r_harness import M4RWorld

ARTIFACT = "p1_workspace_copy"


def _manual(w: M4RWorld, title: str = "Queue answers 409") -> object:
    """A manual build task started from the dashboard's API (the response)."""
    return w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": "app", "mode": "code", "start": True},
    )


def _repo_file(w: M4RWorld, rel: str, text: str, mode: int = 0o640) -> None:
    path = w.repo_path / rel
    path.write_text(text)
    path.chmod(mode)


def test_copy_list_copies_ignored_file(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    _repo_file(w, ".env.test", "DB=local\n", 0o640)
    w.edit_repo(workspace={"copy": [".env.test"]})
    w.start()
    try:
        r = _manual(w)
        assert r.status_code == 201, r.text
        task_id = r.json()["id"]
        copied = w.worktree_of(task_id) / ".env.test"
        assert copied.read_text() == "DB=local\n"
        mode = oct(copied.stat().st_mode & 0o777)
        assert mode == "0o640"  # the mode was kept
        events = [
            e["entries"]
            for e in w.call(w.core.events_for, "task", task_id)
            if e["kind"] == "workspace.copied"
        ]
        assert events == [[".env.test"]]
        w.record(
            "1 an ignored file is in the new worktree",
            copied=[copied.read_text().strip(), mode],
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
        r = _manual(w)
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert repr(bad) in detail
        task_id = w.rows("SELECT id FROM tasks")[0]["id"]
        # nothing was copied: the good entry is not there either (the
        # refused start recorded no worktree on the task)
        wt = w.config.settings.worktree_root / "app" / task_id
        assert not (wt / ".env.test").exists()
        assert not w.rows("SELECT 1 FROM runs WHERE task_id = ?", task_id)
        w.record(
            f"2 {bad}: the run does not start, the refusal names entry + reason",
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
        q = w.api("POST", f"/api/tasks/{task_id}/queue")
        assert q.status_code == 200, q.text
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
        r = _manual(w)
        assert r.status_code == 201, r.text
        wt = w.worktree_of(r.json()["id"])
        assert (wt / ".env.test").exists()
        assert not (wt / ".env.secret").exists()
        w.record(
            "1 .worktreeinclude is not read",
            copied=sorted(p.name for p in wt.glob(".env*")),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "worktreeinclude")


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


