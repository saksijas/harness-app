# switchboard/tests/e2e/test_m4_carryovers.py (Task 20)
"""Carry-overs from M3 (spec §17 scenario 14; §19).

Failure modes: create_task(start=True) refused after creation not returning
the task id (the orchestrator creates it twice); /queue on a task locked to
another runtime accepted; a read-only review run's git env missing the
safe.directory entries; the runs_task index missing."""

import json

import yaml

from switchboard.core import worktrees
from tests.e2e.m4_harness import Agents, World
from tests.e2e.test_m4_delivery import _to_review_approved

ARTIFACT_KEYS = (
    "m4_carryovers",
    (
        "create_task",
        "queue_locked",
        "safe_directory",
        "indexes",
        "steps",
        "candidates",
        "validations",
        "verdicts",
        "ops",
        "prs",
        "telegram",
        "cycles",
    ),
)

SNAPSHOT_KEYS = (
    "steps",
    "candidates",
    "validations",
    "verdicts",
    "ops",
    "prs",
    "telegram",
    "cycles",
)


def _safe_directories(env: dict[str, str]) -> list[str]:
    """The `safe.directory` values a GIT_CONFIG_KEY_n/VALUE_n env carries."""
    n = int(env.get("GIT_CONFIG_COUNT", "0"))
    return [
        env[f"GIT_CONFIG_VALUE_{i}"]
        for i in range(n)
        if env.get(f"GIT_CONFIG_KEY_{i}") == "safe.directory"
    ]


def _task_count(w: World) -> int:
    return w.call(
        lambda: w.core.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    )


def test_m4_carryovers(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        # 1. a task whose first run was on Codex and whose persona then moved
        # to Claude: POST /tasks/{id}/queue is a 409 naming both (df89805).
        p = w.api(
            "POST",
            "/api/personas",
            json={
                "name": "Solo",
                "role": "build",
                "runtime": "codex",
                "capability": "build",
            },
        )
        assert p.status_code == 201, p.text
        solo = p.json()["id"]
        created = w.api(
            "POST",
            "/api/tasks",
            json={"title": "Locked", "repo": "app", "persona_id": solo, "start": True},
        )
        assert created.status_code == 201, created.text
        locked = created.json()["id"]
        run = w.wait(
            lambda: next(iter(w.call(w.core.list_runs, task_id=locked)), None),
            "the Codex run",
        )
        assert run.runtime == "codex"
        w.call(w.manager.stop, run.id)
        moved = w.api("PATCH", f"/api/personas/{solo}", json={"runtime": "claude"})
        assert moved.status_code == 200, moved.text
        # A locked task is a draft again once the pump has parked it (as in
        # df89805's own test).
        w.call(w.core.queue_task, locked)
        assert w.call(w.manager.pump_queue) == []
        assert w.call(w.core.get_task, locked).status == "draft"
        q = w.api("POST", f"/api/tasks/{locked}/queue")
        assert q.status_code == 409, q.text
        detail = q.json()["detail"]
        assert "codex" in detail and "claude" in detail and "new task" in detail
        assert w.call(w.core.get_task, locked).status == "draft"
        queue_locked = {
            "task": locked,
            "first_run": [run.id, run.runtime],
            "status": q.status_code,
            "detail": detail,
        }

        # 2. the review run of a delivery: read-only, its git env carries
        # exactly two safe.directory entries (its checkout and its repo).
        f = _to_review_approved(w, a)
        rrun = f["review_run"]
        spec = next(s for s, _ in w.fake("codex").started if s.run_id == rrun["id"])
        assert spec.capability == "read_only"
        env, pinned = w.call(worktrees.readonly_git_env, spec.git_dir, spec.cwd)
        safe = _safe_directories(env)
        assert safe == [str(spec.cwd.absolute()), str(spec.git_dir.absolute().parent)]
        assert "*" not in safe
        safe_directory = {
            "run": rrun["id"],
            "capability": spec.capability,
            "cwd": str(spec.cwd),
            "git_dir": str(spec.git_dir),
            "safe_directory": safe,
            "pinned": pinned,
        }

        # 3. the runs_task index exists.
        indexes = w.call(
            lambda: [r["name"] for r in w.core.conn.execute("PRAGMA index_list(runs)")]
        )
        assert "runs_task" in indexes
        snap = w.snapshot()

        # 4. a start refused AFTER the task was created (the worktree cannot
        # be made): the orchestrator's create_task(start=True) returns the
        # task id, its status and the error, and says not to create it again.
        wt_repo = tmp_path / "worktrees" / "app"
        wt_repo.chmod(0o500)
        try:
            before = _task_count(w)
            result = w.call(
                w.brain.call_in_wake,
                "user_message",
                "create_task",
                {"title": "Fix the docs", "repo": "app", "body": "x", "start": True},
            )
        finally:
            wt_repo.chmod(0o755)
        assert not result.get("is_error"), result
        payload = json.loads(result["content"][0]["text"])
        assert payload["status"] == "draft"
        assert payload["note"] == "created; do not create it again, use start_run"
        assert payload["error"].startswith(f"task {payload['task_id']} could not start")
        assert _task_count(w) == before + 1
        task = w.call(w.core.get_task, payload["task_id"])
        assert task.status == "draft" and task.title == "Fix the docs"
        create_task = {
            "refused_after_creation": {
                "task_id": payload["task_id"],
                "status": payload["status"],
                "error": payload["error"].split(":", 1)[0],
                "note": payload["note"],
            }
        }
    finally:
        w.stop()

    # 5. no Claude account configured: the refusal comes BEFORE creation
    # (M3c's availability check), so no task exists and nothing is created
    # twice.
    accounts = yaml.safe_load((w.cfg / "accounts.yaml").read_text())
    accounts["accounts"] = [
        x for x in accounts["accounts"] if x["provider"] != "claude"
    ]
    (w.cfg / "accounts.yaml").write_text(yaml.safe_dump(accounts))
    w.start()
    try:
        before = _task_count(w)
        result = w.call(
            w.brain.call_in_wake,
            "user_message",
            "create_task",
            {"title": "No Claude", "repo": "app", "body": "x", "start": True},
        )
        assert result.get("is_error") is True
        assert "claude" in result["content"][0]["text"]
        assert _task_count(w) == before
        create_task["no_claude_account"] = {
            "is_error": True,
            "error": result["content"][0]["text"],
            "tasks_created": _task_count(w) - before,
        }
    finally:
        w.stop()

    w.record(
        "carry-overs",
        create_task=create_task,
        queue_locked=queue_locked,
        safe_directory=safe_directory,
        indexes=sorted(indexes),
        **{k: snap[k] for k in SNAPSHOT_KEYS},
    )
    w.write_artifact("m4_carryovers")
