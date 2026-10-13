"""P1 Task 2 (roadmap 018 W2 + W6): a port block per building task, freed on
close, and a startup sweep of closed tasks' leftovers.

Ways it can fail, written before the code:
1. collision: two tasks of one repo get the same SB_PORT_BASE (or blocks that
   overlap), or the hook of a build runs before its lease exists;
2. crash in close: the worktree removal fails inside `close_task`; the task
   must still close, `before_remove` must not run a second time at the next
   start, the lease must not leak, and the sweep must say so once;
3. exhaustion: a range with no free block fails the third delivery instead of
   making it wait, or the wait never ends when a block is freed;
4. double sweep: a second start sweeps (and records) the same task again;
5. the lease outlives a closed task, so the next task cannot reuse base 20000.
"""

from datetime import timedelta

from switchboard.core import worktrees
from tests.e2e.m4_harness import CHANGE, Agents, open_run, to_build
from tests.e2e.m4r_harness import M4RWorld

ARTIFACT = "p1_port_lease"
DUMP = "env | grep -E '^SB_PORT_BASE' > .switchboard/sb-port"
AFTER_CREATE = {"name": "dump", "phase": "after_create", "run": ["sh", "-c", DUMP]}
BEFORE_REMOVE = {
    "name": "bye",
    "phase": "before_remove",
    "run": ["sh", "-c", "true"],
}


def leases(w: M4RWorld) -> dict[str, int]:
    rows = w.rows("SELECT task_id, base FROM port_leases ORDER BY base")
    return {r["task_id"]: r["base"] for r in rows}


def task_ids(w: M4RWorld) -> set[str]:
    return {r["id"] for r in w.rows("SELECT id FROM tasks")}


def build_of(w: M4RWorld, a: Agents, seen: set[str], title: str) -> tuple[str, dict]:
    """A delivery to its first build run: (its task id, the build run)."""
    before = task_ids(w)
    _, brun = to_build(w, a, seen, title)
    (tid,) = task_ids(w) - before
    return tid, brun


def base_of(w: M4RWorld, task_id: str) -> int:
    got = w.read_worktree(".switchboard/sb-port", task_id).strip()
    assert got.startswith("SB_PORT_BASE=")
    return int(got.split("=")[1])


def swept_events(w: M4RWorld, tid: str) -> list[dict]:
    return [
        e
        for e in w.call(w.core.events_for, "task", tid)
        if e["kind"] == "workspace.swept"
    ]


def deliver(w: M4RWorld, a: Agents, seen: set[str], title: str) -> str:
    """One delivery through an approved review to `delivered`; its task id."""
    tid, brun = build_of(w, a, seen, title)
    a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
    a.finish(brun)
    _, rrun = open_run(w, "review", seen, 60)
    a.review(rrun, verdict="approved")
    a.finish(rrun)
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    return tid


def test_two_tasks_same_repo_distinct_resources(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_repo(hooks=[AFTER_CREATE])
    w.start()
    try:
        a, seen = Agents(w), set()
        first, _ = build_of(w, a, seen, "First delivery")
        second, _ = build_of(w, a, seen, "Second delivery")
        b1, b2 = base_of(w, first), base_of(w, second)
        assert abs(b1 - b2) >= 10
        assert leases(w) == {first: b1, second: b2}
        specs = [s.env for s, _ in w.fake("claude").started if "SB_PORT_BASE" in s.env]
        assert {e["SB_PORT_BASE"] for e in specs} == {str(b1), str(b2)}
        assert w.rows("SELECT COUNT(DISTINCT base) AS n FROM port_leases")[0]["n"] == 2
        slugs = {e["SB_RUN_SLUG"] for e in specs}
        assert slugs == {f"sb_app_{first}", f"sb_app_{second}"}
        w.record(
            "1 two deliveries of one repo: distinct blocks and slugs",
            bases=[b1, b2],
            tasks=[first, second],
            slug_prefix="sb_app_",
            leased_bases=sorted(leases(w).values()),
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_distinct")


def test_lease_freed_on_close(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_repo(hooks=[AFTER_CREATE])
    w.start()
    try:
        a, seen = Agents(w), set()
        first, brun = build_of(w, a, seen, "Queue answers 409")
        assert base_of(w, first) == 20000
        assert leases(w) == {first: 20000}
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        _, rrun = open_run(w, "review", seen, 60)
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        assert leases(w) == {}
        # the next task reuses the freed block
        second, _ = build_of(w, a, seen, "Another delivery")
        assert second != first and base_of(w, second) == 20000
        w.record(
            "2 the block is freed on close and reused",
            after_delivery={},
            next_task_base=20000,
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_freed")


def test_sweep_after_crash_in_close(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_repo(hooks=[AFTER_CREATE, BEFORE_REMOVE])
    real = worktrees.release_worktree
    calls: list[str] = []

    def flaky(repo, path):
        calls.append(str(path))
        if len(calls) == 1:
            raise OSError("git worktree remove failed")
        return real(repo, path)

    monkeypatch.setattr(worktrees, "release_worktree", flaky)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid = deliver(w, a, seen, "Queue answers 409")
        status = w.rows("SELECT status FROM tasks WHERE id = ?", tid)[0]["status"]
        assert status == "done"  # the failing removal did not keep it open
        kept = leases(w).get(tid)
        before = w.rows(
            "SELECT COUNT(*) AS n FROM hook_runs WHERE phase = 'before_remove'"
        )
        assert before[0]["n"] == 1
        kept_events = [
            e
            for e in w.call(w.core.events_for, "task", tid)
            if e["kind"] == "workspace.kept"
        ]
        assert len(kept_events) == 1 and kept_events[0]["task_id"] == tid
        w.restart()
        w.settle()
        swept = [e for e in swept_events(w, tid)]
        assert len(swept) == 1
        assert leases(w) == {}
        runs = w.rows(
            "SELECT COUNT(*) AS n FROM hook_runs WHERE phase = 'before_remove'"
        )
        assert runs[0]["n"] == 1  # exactly once in total
        assert not w.worktree_of(tid).exists()
        data = {
            k: v for k, v in swept[0].items() if k in ("task_id", "ran_before_remove")
        }
        w.restart()
        w.settle()
        again = [e for e in swept_events(w, tid)]
        assert len(again) == 1  # a second start sweeps nothing
        w.record(
            "3 a crash in close: swept once at the next start",
            lease_kept_at_close=kept,
            before_remove_runs=1,
            swept=data,
            swept_after_second_start=1,
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_sweep")


def test_port_range_exhausted_waits(tmp_path, monkeypatch):
    # a third claude account, so the third delivery plans while two build
    w = M4RWorld(
        tmp_path, monkeypatch, accounts=("claude-a", "claude-b", "claude-c", "codex-a")
    )
    w.edit_settings(port_range=[20000, 20019], port_block=10, max_concurrent_runs=4)
    w.edit_repo(hooks=[AFTER_CREATE])
    w.start()
    try:
        a, seen = Agents(w), set()
        w.engine.busy_retry_seconds = 0.05
        first, _ = build_of(w, a, seen, "First delivery")
        second, _ = build_of(w, a, seen, "Second delivery")
        assert leases(w) == {first: 20000, second: 20010}
        # the third passes plan and its gate, then waits for a block
        before = task_ids(w)
        w.admit(
            "Third delivery", "Make POST /queue on a runtime-locked task answer 409."
        )
        (third,) = task_ids(w) - before
        _, prun = open_run(w, "plan", seen)
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        note = "waiting for a free port block (2 of 2 leased)"
        wf = w.rows("SELECT id FROM workflows WHERE task_id = ?", third)[0]["id"]
        w.wait(lambda: w.engine.waiting_reason(wf) == note, "the port wait", 30)
        assert third not in leases(w)
        assert (
            w.rows("SELECT COUNT(*) AS n FROM runs WHERE task_id = ?", third)[0]["n"]
            == 1
        )
        # the first closes: its block goes to the third
        w.call(w.manager.close_task, first, "cancelled")
        w.wait(lambda: leases(w).get(third) == 20000, "the third's lease", 30)
        open_run(w, "build", seen)
        assert base_of(w, third) == 20000
        w.record(
            "4 a full range makes the third delivery wait, then start",
            note=note,
            leased_bases_while_waiting=[20000, 20010],
            leased_bases_after=sorted(leases(w).values()),
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_exhausted")


def test_periodic_sweep_cleans_kept_workspace(tmp_path, monkeypatch):
    """Ways it can fail: a workspace kept after a failed removal stays (with
    its port block) until the next restart; the job sweeps a task twice; the
    operator gets no `workspace.kept` event."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_repo(hooks=[AFTER_CREATE, BEFORE_REMOVE])
    real = worktrees.release_worktree
    calls: list[str] = []

    def flaky(repo, path):
        calls.append(str(path))
        if len(calls) == 1:
            raise OSError("git worktree remove failed")
        return real(repo, path)

    monkeypatch.setattr(worktrees, "release_worktree", flaky)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid = deliver(w, a, seen, "Queue answers 409")
        assert leases(w) == {tid: 20000}  # kept: nothing freed it yet
        runner = w.app.state.jobs
        now = w.call(w.core.clock) + timedelta(minutes=11)
        ran = w.call(runner.tick, now)
        w.call(runner.drain)  # jobs run as tasks
        assert "workspace_sweep" in ran
        assert leases(w) == {} and not w.worktree_of(tid).exists()
        assert len(swept_events(w, tid)) == 1
        again = w.call(runner.tick, now + timedelta(minutes=11))
        w.call(runner.drain)
        assert "workspace_sweep" in again and len(swept_events(w, tid)) == 1
        w.record(
            "5 the periodic job sweeps a kept workspace without a restart",
            swept=len(swept_events(w, tid)),
            leases_after={},
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_periodic")
