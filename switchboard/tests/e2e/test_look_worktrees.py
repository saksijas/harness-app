"""Pair Task 23: the Worktrees page (`GET /api/worktrees`, `POST
/api/worktrees/cleanup`, `worktrees.is_dirty`, `workspace_sweep.sweep_task`).

Real git worktrees (M4RWorld), a real daemon, fakes only at the agent runtime.

Ways it could fail, written down before the code:
1. a worktree missing from the list, or listed twice (a task's own worktree
   and its workspace row are one path);
2. Clean up offered or accepted while a run is live (the agent is in there);
3. a cleanup that loses the plan, the branch or its commits, or leaves the
   task open, or leaves the directory;
4. a dirty flag read through the worktree's own `.git` file (the worker
   writes it), so a planted `.git` hides the change or runs its config;
5. a disk walk that follows a symlink out of the worktree, or never ends on a
   huge tree (capped: `disk_bytes` is None past the cap);
6. a delivery workspace cleaned from under its delivery;
7. a leftover (a closed task's worktree still on disk) that no button removes.
"""

import subprocess
from pathlib import Path

from switchboard.core import worktrees
from switchboard.web import worktrees_api
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4r_harness import M4RWorld

ARTIFACT = "look_worktrees"


def call(w: M4RWorld, method: str, path: str, json=None, status: int = 200):
    r = w.api(method, path, json=json)
    assert r.status_code == status, (r.status_code, r.text)
    return r.json()


def rows(w: M4RWorld) -> list[dict]:
    return call(w, "GET", "/api/worktrees")["rows"]


def row(w: M4RWorld, tid: str) -> dict:
    (got,) = [r for r in rows(w) if r["task_id"] == tid]
    return got


def manual(w: M4RWorld, title: str) -> tuple[str, dict]:
    """A started manual task and its (live) run."""
    tid = call(
        w,
        "POST",
        "/api/tasks",
        {"title": title, "repo": "app", "mode": "code", "start": True},
        status=201,
    )["id"]
    run = w.wait(
        lambda: next(iter(w.api("GET", f"/api/tasks/{tid}").json()["runs"]), None),
        "the manual run",
    )
    return tid, run


def running_task(w: M4RWorld) -> str:
    tid, _ = manual(w, "Live work")
    return tid


def idle_task(w: M4RWorld) -> str:
    tid, run = manual(w, "Resting work")
    w.call(w.manager.turn_finished, run["id"], "done")
    w.wait(lambda: not row(w, tid)["live_run"], "the run to rest")
    return tid


def leftover_task(w: M4RWorld) -> str:
    """A closed task whose worktree is still on disk (a crash in close)."""
    tid, run = manual(w, "Closed work")
    w.call(w.manager.turn_finished, run["id"], "done")
    w.wait(lambda: not row(w, tid)["live_run"], "the run to rest")
    w.call(w.core.set_task_status, tid, "cancelled")
    return tid


def worktree(w: M4RWorld, tid: str) -> Path:
    return w.worktree_of(tid)


def git(w: M4RWorld, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(w.repo_path), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def tracked(w: M4RWorld, tid: str) -> Path:
    first = git(w, "ls-files").splitlines()[0]
    return worktree(w, tid) / first


def facts(r: dict) -> dict:
    keys = ("repo", "task_id", "task_status", "kind", "dot", "state")
    keys += ("dirty", "live_run", "can_clean")
    return {k: r[k] for k in keys}


def test_lists_every_worktree(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        live = running_task(w)
        idle = idle_task(w)
        left = leftover_task(w)
        draft = call(
            w, "POST", "/api/tasks", {"title": "Draft", "repo": "app"}, status=201
        )["id"]
        got = rows(w)
        assert len({r["path"] for r in got}) == len(got) == 3, got  # 1: none twice
        assert draft not in {r["task_id"] for r in got}
        by = {r["task_id"]: r for r in got}
        assert by[live]["live_run"] is True and by[live]["can_clean"] is False
        assert by[live]["kind"] == "task" and by[live]["state"] == "Working"
        assert by[idle]["live_run"] is False and by[idle]["can_clean"] is True
        assert by[left]["kind"] == "leftover" and by[left]["can_clean"] is True
        assert by[left]["task_status"] == "cancelled"
        assert by[idle]["branch"] == f"sb/{idle}"
        assert by[idle]["task_title"] == "Resting work" and by[idle]["repo"] == "app"

        # sizes come from a background walk, never the request path
        def sized() -> list[dict] | None:
            now = rows(w)
            return now if all(r["disk_bytes"] for r in now) else None

        got = w.wait(sized, "the disk sizes")
        assert all(r["disk_bytes"] > 0 for r in got)
        total = call(w, "GET", "/api/worktrees")["total_bytes"]
        assert total == sum(r["disk_bytes"] for r in got)
        for r in sorted(got, key=lambda r: r["task_title"]):
            w.record("listed", **facts(r))
        write_world_artifact(w, ARTIFACT, "listed")
    finally:
        w.stop()


def test_cleanup_refused_while_a_run_is_live(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        live = running_task(w)
        body = call(w, "POST", "/api/worktrees/cleanup", {"task_id": live}, status=409)
        assert "run is live" in str(body)
        assert worktree(w, live).is_dir()
        assert w.api("GET", f"/api/tasks/{live}").json()["status"] == "active"
        call(w, "POST", "/api/worktrees/cleanup", {"task_id": "t_nope"}, status=404)
        draft = call(
            w, "POST", "/api/tasks", {"title": "Draft", "repo": "app"}, status=201
        )["id"]
        call(w, "POST", "/api/worktrees/cleanup", {"task_id": draft}, status=404)
        w.record("refused", live=True)
        write_world_artifact(w, ARTIFACT, "refused")
    finally:
        w.stop()


def test_cleanup_keeps_the_plan_and_removes_the_dir(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        idle = idle_task(w)
        wt = worktree(w, idle)
        (wt / ".switchboard").mkdir(exist_ok=True)
        (wt / ".switchboard" / "plan.md").write_text("# The plan\n")
        out = call(w, "POST", "/api/worktrees/cleanup", {"task_id": idle})
        assert out["plan_kept"] is True and not Path(out["removed"]).exists()
        assert not wt.exists()
        assert w.api("GET", f"/api/tasks/{idle}").json()["status"] == "cancelled"
        assert f"sb/{idle}" in git(w, "branch", "--list", f"sb/{idle}")  # commits stay
        assert w.api("GET", f"/api/tasks/{idle}/plans").json()  # the saved copy
        assert idle not in {r["task_id"] for r in rows(w)}
        w.record("cleaned", plan_kept=True, status="cancelled")
        write_world_artifact(w, ARTIFACT, "cleaned")
    finally:
        w.stop()


def test_leftover_is_swept(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        left = leftover_task(w)
        wt = worktree(w, left)
        assert row(w, left)["kind"] == "leftover" and wt.is_dir()
        out = call(w, "POST", "/api/worktrees/cleanup", {"task_id": left})
        assert out["removed"] == str(wt) and not wt.exists()
        assert out["plan_kept"] is False
        assert w.api("GET", f"/api/tasks/{left}").json()["status"] == "cancelled"
        assert left not in {r["task_id"] for r in rows(w)}
        # nothing left to clean now
        call(w, "POST", "/api/worktrees/cleanup", {"task_id": left}, status=404)
        w.record("swept", leftover=True)
        write_world_artifact(w, ARTIFACT, "swept")
    finally:
        w.stop()


def test_dirty_flag_is_read_through_the_admin_dir(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        idle = idle_task(w)
        assert row(w, idle)["dirty"] is False
        file = tracked(w, idle)
        file.write_text("changed\n")
        # a planted .git file (the worker writes it) is never followed
        (worktree(w, idle) / ".git").write_text("gitdir: /nonexistent/elsewhere\n")
        worktrees_api.forget_cache()
        assert row(w, idle)["dirty"] is True
        w.record("dirty", dirty=True)
        write_world_artifact(w, ARTIFACT, "dirty")
    finally:
        w.stop()


def test_disk_walk_never_follows_symlinks(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        idle = idle_task(w)
        (worktree(w, idle) / "root").symlink_to("/")
        worktrees_api.forget_cache()
        size = w.wait(lambda: row(w, idle)["disk_bytes"], "the disk size")
        assert size < 50_000_000
        big = tmp_path / "big"
        big.mkdir()
        for n in range(10):
            (big / f"f{n}").write_text("x")
        assert worktrees_api.disk_bytes(big, cap=3) is None  # past the cap
        assert worktrees_api.disk_bytes(big) == 10
        assert worktrees_api.disk_bytes(tmp_path / "missing") is None
        link = tmp_path / "link"
        link.symlink_to(big)  # a top-level link is not walked
        assert worktrees_api.disk_bytes(link) is None
        w.record("walked", bounded=True)
        write_world_artifact(w, ARTIFACT, "walked")
    finally:
        w.stop()


def test_a_delivery_workspace_is_listed_never_cleaned(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        tid = call(
            w, "POST", "/api/tasks", {"title": "Delivery", "repo": "app"}, status=201
        )["id"]
        space = tmp_path / "candidate"
        space.mkdir()
        (space / "a.txt").write_text("a")
        w.call(
            lambda: _add_workspace(w, tid, str(space)),
        )
        (got,) = [r for r in rows(w) if r["task_id"] == tid]
        assert got["kind"] == "workspace" and got["can_clean"] is False
        out = call(w, "POST", "/api/worktrees/cleanup", {"task_id": tid}, status=409)
        assert "delivery" in str(out)
        assert space.is_dir()
        w.record("workspace", **facts(got))
        write_world_artifact(w, ARTIFACT, "workspace")
    finally:
        w.stop()


def _add_workspace(w: M4RWorld, tid: str, path: str) -> None:
    from switchboard.workflow import transitions

    with w.core.tx():
        transitions.add_workspace_tx(w.core, task_id=tid, kind="candidate", path=path)


def _boom(*args, **kwargs):
    raise RuntimeError("git worktree remove failed")


def _set(w: M4RWorld, tid: str, **cols: str) -> None:
    def go() -> None:
        with w.core.tx():
            for col, val in cols.items():
                w.core.conn.execute(
                    f"UPDATE tasks SET {col} = ? WHERE id = ?", (val, tid)
                )

    w.call(go)


def test_a_delivery_task_is_never_cleanable(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        both = idle_task(w)  # a delivery whose worktree is also a live workspace
        plain = idle_task(w)  # a delivery with only its build worktree
        _set(w, both, workflow="deliver")
        _set(w, plain, workflow="deliver")
        path = str(worktree(w, both))
        w.call(lambda: _add_workspace(w, both, path))
        got = row(w, both)
        assert got["kind"] == "workspace" and got["can_clean"] is False
        assert len([r for r in rows(w) if r["task_id"] == both]) == 1
        got = row(w, plain)
        assert got["kind"] == "task" and got["can_clean"] is False
        for tid in (both, plain):
            out = call(
                w, "POST", "/api/worktrees/cleanup", {"task_id": tid}, status=409
            )
            assert "delivery" in str(out)
            assert worktree(w, tid).is_dir()
            assert w.api("GET", f"/api/tasks/{tid}").json()["status"] == "active"
        w.record("delivery", kinds=sorted(r["kind"] for r in rows(w)))
        write_world_artifact(w, ARTIFACT, "delivery")
    finally:
        w.stop()


def test_a_leftover_with_a_live_run_has_no_button(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        tid = running_task(w)
        _set(w, tid, status="cancelled")
        got = row(w, tid)
        assert got["kind"] == "leftover" and got["live_run"] is True
        assert got["can_clean"] is False
        call(w, "POST", "/api/worktrees/cleanup", {"task_id": tid}, status=409)
        w.record("live_leftover", can_clean=False)
        write_world_artifact(w, ARTIFACT, "live_leftover")
    finally:
        w.stop()


def test_a_failed_removal_says_what_happens_next(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        idle = idle_task(w)
        left = leftover_task(w)
        monkeypatch.setattr(worktrees, "release_worktree", _boom)
        # an open task: closed, its worktree still there, now a leftover
        out = call(w, "POST", "/api/worktrees/cleanup", {"task_id": idle}, status=502)
        text = str(out)
        assert "still on disk" in text and "leftover" in text and "10 minutes" in text
        assert w.api("GET", f"/api/tasks/{idle}").json()["status"] == "cancelled"
        assert row(w, idle)["kind"] == "leftover"
        # a leftover whose sweep fails
        out = call(w, "POST", "/api/worktrees/cleanup", {"task_id": left}, status=502)
        assert "10 minutes" in str(out) and worktree(w, left).is_dir()
        # the retry works once git does
        monkeypatch.undo()
        call(w, "POST", "/api/worktrees/cleanup", {"task_id": idle})
        assert not worktree(w, idle).exists()
        w.record("retried", ok=True)
        write_world_artifact(w, ARTIFACT, "retry")
    finally:
        w.stop()


def test_an_unregistered_repo_names_the_path(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        idle = idle_task(w)
        left = leftover_task(w)
        _set(w, idle, repo="ghost")
        _set(w, left, repo="ghost")
        for tid in (idle, left):
            out = call(
                w, "POST", "/api/worktrees/cleanup", {"task_id": tid}, status=502
            )
            assert "no sweep will remove" in str(out)
            assert str(worktree(w, tid)) in str(out)
            assert worktree(w, tid).is_dir()
        assert w.api("GET", f"/api/tasks/{idle}").json()["status"] == "active"
        w.record("unregistered", refused=True)
        write_world_artifact(w, ARTIFACT, "unregistered")
    finally:
        w.stop()
