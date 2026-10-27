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

031 Task 14: the tasks are manual tasks, which lease their block at start as
a delivery's build did (Deliver went with B; a composed task's agents lease
none: gap G3). Workspace hooks run for no task now (G3), so the block is read
from the lease and the agent's env, and a full range refuses a manual start
(a delivery's build waited).
"""

from datetime import timedelta

import pytest

from switchboard.core import worktrees
from switchboard.core.runs import PortsExhausted
from tests.e2e.m4r_harness import M4RWorld

ARTIFACT = "p1_port_lease"


def leases(w: M4RWorld) -> dict[str, int]:
    rows = w.rows("SELECT task_id, base FROM port_leases ORDER BY base")
    return {r["task_id"]: r["base"] for r in rows}


def start(w: M4RWorld, title: str) -> tuple[str, str | None]:
    """A manual build task started from the dashboard's API: (its id, its
    run id or None when the start was refused)."""
    r = w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": "app", "body": "probe", "mode": "code",
              "start": True},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    w.settle()
    runs = w.rows("SELECT id FROM runs WHERE task_id = ?", tid)
    return tid, (runs[0]["id"] if runs else None)


def env_of(w: M4RWorld, run_id: str) -> dict[str, str]:
    (spec,) = [s for s, _ in w.fake("claude").started if s.run_id == run_id]
    return spec.env


def swept_events(w: M4RWorld, tid: str) -> list[dict]:
    return [
        e
        for e in w.call(w.core.events_for, "task", tid)
        if e["kind"] == "workspace.swept"
    ]


def close(w: M4RWorld, tid: str) -> None:
    w.call(w.manager.close_task, tid, "done")
    w.settle()


def flaky_release(monkeypatch) -> list[str]:
    """The first worktree removal fails (a crash in close)."""
    real = worktrees.release_worktree
    calls: list[str] = []

    def flaky(repo, path):
        calls.append(str(path))
        if len(calls) == 1:
            raise OSError("git worktree remove failed")
        return real(repo, path)

    monkeypatch.setattr(worktrees, "release_worktree", flaky)
    return calls


def test_two_tasks_same_repo_distinct_resources(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        first, r1 = start(w, "First task")
        second, r2 = start(w, "Second task")
        assert r1 and r2
        got = leases(w)
        b1, b2 = got[first], got[second]
        assert abs(b1 - b2) >= 10 and len(got) == 2
        envs = [env_of(w, r1), env_of(w, r2)]
        assert [e["SB_PORT_BASE"] for e in envs] == [str(b1), str(b2)]
        slugs = {e["SB_RUN_SLUG"] for e in envs}
        assert slugs == {f"sb_app_{first}", f"sb_app_{second}"}
        w.record(
            "1 two tasks of one repo: distinct blocks and slugs",
            bases=[b1, b2],
            tasks=[first, second],
            slug_prefix="sb_app_",
            leased_bases=sorted(got.values()),
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_distinct")


def test_lease_freed_on_close(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        first, _ = start(w, "Queue answers 409")
        assert leases(w) == {first: 20000}
        close(w, first)
        assert leases(w) == {}
        # the next task reuses the freed block
        second, run = start(w, "Another task")
        assert second != first and leases(w) == {second: 20000}
        assert env_of(w, str(run))["SB_PORT_BASE"] == "20000"
        w.record(
            "2 the block is freed on close and reused",
            after_close={},
            next_task_base=20000,
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_freed")


def test_sweep_after_crash_in_close(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    flaky_release(monkeypatch)
    w.start()
    try:
        tid, _ = start(w, "Queue answers 409")
        close(w, tid)
        status = w.rows("SELECT status FROM tasks WHERE id = ?", tid)[0]["status"]
        assert status == "done"  # the failing removal did not keep it open
        kept = leases(w).get(tid)
        kept_events = [
            e
            for e in w.call(w.core.events_for, "task", tid)
            if e["kind"] == "workspace.kept"
        ]
        assert len(kept_events) == 1 and kept_events[0]["task_id"] == tid
        w.restart()
        w.settle()
        swept = swept_events(w, tid)
        assert len(swept) == 1
        assert leases(w) == {}
        assert not w.worktree_of(tid).exists()
        data = {k: v for k, v in swept[0].items() if k == "task_id"}
        w.restart()
        w.settle()
        assert len(swept_events(w, tid)) == 1  # a second start sweeps nothing
        w.record(
            "3 a crash in close: swept once at the next start",
            lease_kept_at_close=kept,
            swept=data,
            swept_after_second_start=1,
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_sweep")


def test_port_range_exhausted_refuses_a_manual_start(tmp_path, monkeypatch):
    w = M4RWorld(
        tmp_path, monkeypatch, accounts=("claude-a", "claude-b", "claude-c", "codex-a")
    )
    w.edit_settings(port_range=[20000, 20019], port_block=10, max_concurrent_runs=4)
    w.start()
    try:
        first, _ = start(w, "First task")
        second, _ = start(w, "Second task")
        assert leases(w) == {first: 20000, second: 20010}
        r = w.api(
            "POST", "/api/tasks", json={"title": "Third task", "repo": "app",
                                        "body": "probe", "mode": "code"},
        )  # fmt: skip
        assert r.status_code == 201, r.text
        third = r.json()["id"]
        note = "waiting for a free port block (2 of 2 leased)"
        with pytest.raises(PortsExhausted) as refused:
            w.call(w.manager.start_task, third)
        assert str(refused.value) == note
        assert third not in leases(w)
        assert not w.rows("SELECT id FROM runs WHERE task_id = ?", third)
        # the first closes: its block goes to the third's next start
        close(w, first)
        assert w.call(w.manager.start_task, third) is not None
        w.settle()
        assert leases(w).get(third) == 20000
        w.record(
            "4 a full range refuses a manual start; a freed block starts it",
            refused=note,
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
    flaky_release(monkeypatch)
    w.start()
    try:
        tid, _ = start(w, "Queue answers 409")
        close(w, tid)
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
