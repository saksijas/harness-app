"""workspace Task 3, E2E `tree` (spec 2026-10-28-workspace-ui §6): GET
/api/workspace/tree on the real daemon over real git worktrees of two repos.
Artifact: `artifacts/workspace-tree.e2e.json`.

The world: `app` with its main checkout, three task worktrees (one running
with skip permissions on and two commits ahead of a main that moved one
commit on; one quiet past the heartbeat's threshold; one waiting on a
question with two ended runs before it) and a leftover; `lib` with its main
checkout and a composed task's two agents (one idle on Codex, one failed).

Failure modes, written before the code (AGENTS.md):
1. A repo, its main checkout, a task worktree or the leftover is missing,
   or a repo shows another repo's rows.
2. A state is wrong: running, quiet, waiting, idle, failed each appear
   exactly where their runs are; quiet has no minutes.
3. Ended runs are listed with the live ones instead of folded (`earlier`),
   or are lost.
4. Ahead/behind are swapped, missing for a task branch, or made up for the
   main checkout.
5. A composed agent's session does not name its agent.
6. The permission mode is not the run's own (skips, Codex sandboxed).
7. The tree's rows disagree with GET /api/worktrees (the factored query).
"""

from datetime import timedelta
from pathlib import Path

from switchboard.core import worktrees
from switchboard.core.store import iso, new_id
from tests.e2e.m4_harness import commit_files
from tests.e2e.ws_harness import TreeWorld


def _seed(w: TreeWorld) -> dict[str, str]:
    core, config = w.core, w.manager.config
    root = Path(config.settings.worktree_root)
    # the periodic sweep would remove the leftover (a job never run is due)
    core.set_kv("jobs.workspace_sweep.last_run", core.clock().isoformat())
    ids: dict[str, str] = {}

    def task(name: str, title: str, alias: str, status: str = "active") -> str:
        w.clock.advance(timedelta(minutes=1))  # created_at orders the rows
        tid = core.create_task(title, alias).id
        path, branch = worktrees.ensure_worktree(config.repo(alias), root, tid)
        core.set_task_worktree(tid, str(path), branch)
        with core.tx():
            core.conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
        ids[name] = tid
        return tid

    def run(tid: str, status: str, *, ago: int = 0, runtime: str = "claude") -> str:
        w.clock.advance(timedelta(seconds=1))
        rid, now = new_id("r"), core.clock()
        with core.tx():
            core.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, worktree,"
                " branch, status, last_activity_at, created_at)"
                " VALUES (?, ?, ?, 'build', ?, NULL, ?, ?, ?, ?)",
                (
                    rid, tid, runtime, f"{runtime}-a", f"sb/{tid}", status,
                    iso(now - timedelta(minutes=ago)), iso(now),
                ),
            )  # fmt: skip
        return rid

    running = task("running", "Running build", "app")
    run(running, "running")
    ids["running_run"] = rid = run(running, "running")
    core.record_event("run", rid, "run.runtime.skip_permissions", on=True)
    core.record_run_message(rid, "Writing the **failing** test now.\nmore")
    quiet = task("quiet", "Quiet build", "app")
    ids["quiet_run"] = run(quiet, "running", ago=30)
    waiting = task("waiting", "Waiting build", "app")
    run(waiting, "done")
    run(waiting, "stopped")
    ids["waiting_run"] = asked = run(waiting, "waiting")
    core.raise_question(asked, "free_text", {"text": "Which table?"})
    task("leftover", "Closed build", "app", status="cancelled")

    w.clock.advance(timedelta(minutes=1))
    parent = core.create_task("Composed job", "lib").id
    ids["composed"] = parent
    with core.tx():
        core.conn.execute(
            "INSERT INTO composed_tasks (task_id, goal, updated_at) VALUES (?, 'g', ?)",
            (parent, core.now()),
        )
    for ordinal, (name, status, runtime) in enumerate(
        (("idle_agent", "idle", "codex"), ("failed_agent", "failed", "claude")),
        start=1,
    ):
        child = task(name, f"Agent {ordinal}", "lib")
        rid = run(child, status, runtime=runtime)
        ids[f"{name}_run"] = rid
        with core.tx():
            core.conn.execute(
                "UPDATE tasks SET parent_id = ? WHERE id = ?", (parent, child)
            )
            core.conn.execute(
                "INSERT INTO compose_agents (agent_id, task_id, run_id, ordinal,"
                " capability, runtime, state, brief_digest, created_at)"
                " VALUES (?, ?, ?, ?, 'build', ?, ?, 'd', ?)",
                (child, parent, rid, ordinal, runtime,
                 "idle" if status == "idle" else "stopped", core.now()),
            )  # fmt: skip
    return ids


def test_tree(tmp_path, monkeypatch):
    w = TreeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        ids = w.call(_seed, w)
        running_path = Path(w.call(w.core.get_task, ids["running"]).worktree)
        commit_files(running_path, {"a.py": "1\n"}, "one", w.clock)
        commit_files(running_path, {"b.py": "2\n"}, "two", w.clock)
        commit_files(w.repo_path, {"later.py": "3\n"}, "main moves on", w.clock)
        tree = w.tree()
        listed = w.api("GET", "/api/worktrees").json()["rows"]
    finally:
        w.stop()

    repos = {r["alias"]: r for r in tree["repos"]}
    assert list(repos) == ["app", "lib"]  # 1
    app, lib = repos["app"]["worktrees"], repos["lib"]["worktrees"]
    assert [x["kind"] for x in app] == ["main", "task", "task", "task", "leftover"]
    assert [x["kind"] for x in lib] == ["main", "task", "task"]
    assert app[0]["key"] == "main:app" and app[0]["task_id"] is None
    assert (app[0]["ahead"], app[0]["behind"]) == (None, None)  # 4
    by_task = {x["task_id"]: x for x in app + lib if x["task_id"]}

    def states(name: str) -> list[str]:
        return [s["state"] for s in by_task[ids[name]]["sessions"]]

    assert states("running") == ["running", "running"]  # 2
    assert states("quiet") == ["quiet"]
    # quiet 30 minutes when seeded; the clock moved on while the rest was
    assert by_task[ids["quiet"]]["sessions"][0]["quiet_minutes"] >= 30
    assert states("waiting") == ["waiting"]
    assert states("idle_agent") == ["idle"]
    assert states("failed_agent") == ["failed"]
    earlier = by_task[ids["waiting"]]["earlier"]  # 3
    assert [s["state"] for s in earlier] == ["ended", "ended"]
    head = by_task[ids["running"]]
    assert (head["ahead"], head["behind"]) == (2, 1)  # 4
    newest = head["sessions"][0]
    assert newest["run_id"] == ids["running_run"]
    assert newest["permission_mode"] == "skips"  # 6
    assert newest["last_line"] == "Writing the **failing** test now."
    agent = by_task[ids["idle_agent"]]["sessions"][0]
    assert agent["agent_id"] == ids["idle_agent"]  # 5
    assert agent["permission_mode"] == "sandboxed"
    assert by_task[ids["running"]]["sessions"][0]["agent_id"] is None
    assert sorted(x["path"] for x in app + lib if x["kind"] != "main") == sorted(
        r["path"] for r in listed
    )  # 7

    def shown(x: dict) -> dict:
        def session(s: dict) -> dict:
            return {k: s[k] for k in ("run_id", "agent_id", "state", "quiet_minutes",
                                      "age_seconds", "last_line", "permission_mode",
                                      "runtime")}  # fmt: skip

        return {
            "key": x["key"],
            "kind": x["kind"],
            "path": str(Path(x["path"]).relative_to(tmp_path)),
            "branch": x["branch"],
            "task_title": x["task_title"],
            "dirty": x["dirty"],
            "ahead": x["ahead"],
            "behind": x["behind"],
            "sessions": [session(s) for s in x["sessions"]],
            "earlier": [session(s) for s in x["earlier"]],
        }

    w.record(
        "1 two repos, their worktrees and sessions",
        repos=[
            {
                "alias": r["alias"],
                "default_branch": r["default_branch"],
                "worktrees": [shown(x) for x in r["worktrees"]],
            }
            for r in tree["repos"]
        ],
    )
    w.write_artifact("workspace-tree")
