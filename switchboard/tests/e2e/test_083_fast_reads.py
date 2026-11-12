"""083 S1, E2E `fast_reads`: GET /api/worktrees and GET /api/workspace/tree
build cards only for the worktrees that exist on disk. Artifact:
`artifacts/083_fast_reads.e2e.json`.

The world: 40 closed tasks whose recorded worktrees are gone, 3 open tasks on
disk (real git worktrees) and one helper child on disk, folded into its
parent's card.

Failure modes, written before the code (AGENTS.md):
1. Cards are built for the closed tasks whose worktree is gone (the cost).
2. The folded child's row loses its state (it gets no card of its own once the
   second per-id pass is gone).
3. The parent of the folded child is not among the built cards.
4. The rows change: a row is missing, extra or reordered.
5. The tree and the list disagree.
7. A folded child whose parent's worktree is gone loses its row or state,
   or its parent is built anyway.
6. A second `cards_pass`/`cards_for` call per folded child is made.
"""

from datetime import timedelta
from pathlib import Path

from switchboard.core import worktrees
from switchboard.web import cards, worktrees_api
from tests.e2e.ws_harness import TreeWorld


def _seed(w: TreeWorld) -> dict:
    core, config = w.core, w.manager.config
    root = Path(config.settings.worktree_root)
    core.set_kv("jobs.workspace_sweep.last_run", core.clock().isoformat())
    ids: dict = {"closed": [], "open": []}

    def task(title: str, status: str, *, real: bool) -> str:
        w.clock.advance(timedelta(minutes=1))
        tid = core.create_task(title, "app").id
        if real:
            path, branch = worktrees.ensure_worktree(config.repo("app"), root, tid)
        else:
            path, branch = root / "gone" / tid, f"sb/{tid}"
        core.set_task_worktree(tid, str(path), branch)
        with core.tx():
            core.conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
        return tid

    for n in range(40):
        ids["closed"].append(task(f"Closed {n}", "done", real=False))
    for n in range(3):
        ids["open"].append(task(f"Open {n}", "active", real=True))
    ids["child"] = task("Reviewer", "active", real=True)
    with core.tx():
        core.conn.execute(
            "INSERT INTO runs (id, task_id, runtime, role, account, worktree,"
            " branch, status, last_activity_at, created_at)"
            " VALUES ('r_parent', ?, 'claude', 'build', 'claude-a', NULL, 'b',"
            " 'done', ?, ?)",
            (ids["open"][0], core.now(), core.now()),
        )
        core.conn.execute(
            "INSERT INTO helper_requests (id, parent_task_id, parent_run_id, kind,"
            " brief, state, child_task_id, created_at, updated_at)"
            " VALUES ('h1', ?, 'r_parent', 'review', 'b', 'running', ?, 'n', 'n')",
            (ids["open"][0], ids["child"]),
        )
    # a folded child whose parent's worktree is gone: the child is its own row
    ids["gone_parent"] = task("Gone parent", "active", real=False)
    ids["orphan"] = task("Orphan reviewer", "active", real=True)
    with core.tx():
        core.conn.execute(
            "INSERT INTO runs (id, task_id, runtime, role, account, worktree,"
            " branch, status, last_activity_at, created_at)"
            " VALUES ('r_gone', ?, 'claude', 'build', 'claude-a', NULL, 'b',"
            " 'done', ?, ?)",
            (ids["gone_parent"], core.now(), core.now()),
        )
        core.conn.execute(
            "INSERT INTO helper_requests (id, parent_task_id, parent_run_id, kind,"
            " brief, state, child_task_id, created_at, updated_at)"
            " VALUES ('h2', ?, 'r_gone', 'review', 'b', 'running', ?, 'n', 'n')",
            (ids["gone_parent"], ids["orphan"]),
        )
    return ids


def test_fast_reads(tmp_path, monkeypatch):
    seen: list[list[str]] = []
    real = cards.cards_pass

    def spy(core, task_ids, *a, **kw):
        task_ids = list(task_ids)
        seen.append(task_ids)
        return real(core, task_ids, *a, **kw)

    w = TreeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        ids = w.call(_seed, w)
        # `cards_for` reaches the pass through cards.py, the rows through
        # worktrees_api: wrap both so the spy sees every build
        monkeypatch.setattr(cards, "cards_pass", spy)
        monkeypatch.setattr(worktrees_api, "cards_pass", spy)
        listed = w.api("GET", "/api/worktrees").json()["rows"]
        after_list = len(seen)
        tree = w.tree()
    finally:
        w.stop()

    expect = ids["open"] + [ids["child"], ids["orphan"]]
    on_disk = set(expect)
    assert after_list == 1  # 6: one pass for the list
    assert len(seen) == 2  # and one for the tree
    for call in seen:
        assert not set(call) & set(ids["closed"])  # 1
        assert set(call) == on_disk  # 3
        assert ids["gone_parent"] not in call  # 7
    assert [r["task_id"] for r in listed] == expect  # 4
    by_task = {r["task_id"]: r for r in listed}
    assert by_task[ids["child"]]["state"] == "Working"  # 2
    assert by_task[ids["orphan"]]["state"] == "Working"  # 7: its own row
    tree_rows = [
        x for r in tree["repos"] for x in r["worktrees"] if x["kind"] != "main"
    ]
    assert sorted(x["path"] for x in tree_rows) == sorted(
        r["path"] for r in listed
    )  # 5

    w.record(
        "1 cards for the worktrees on disk only",
        closed_tasks=len(ids["closed"]),
        cards_built_for=sorted(len(c) for c in seen),
        rows=[
            {
                "title": r["task_title"],
                "kind": r["kind"],
                "state": r["state"],
                "path": str(Path(r["path"]).relative_to(tmp_path)),
            }
            for r in listed
        ],
    )
    w.write_artifact("083_fast_reads")
