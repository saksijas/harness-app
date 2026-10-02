import sqlite3
import threading
from pathlib import Path

import pytest

from switchboard.core.migrations import schema_version
from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect


def _task_and_run(core: Core, status: str | None = None):
    task = core.create_task("t", "app")
    assert core.claim_workspace(task.id, holder="start")
    run = core.create_run(
        task.id, "claude", "build", "claude-a", "/w", "b", bind_reservation=True
    )
    if status:
        core.set_run_status(run.id, status)
    return task, run


def test_migration_one_creates_the_table(tmp_path: Path) -> None:
    conn = connect(tmp_path / "m.db")
    assert schema_version(conn) >= 1
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(reservations)")}
    assert {"task_id", "run_id", "holder", "released_at"} <= cols


def test_second_claim_loses_and_unknown_task_raises(core: Core) -> None:
    task = core.create_task("t", "app")
    assert core.claim_workspace(task.id, holder="start") is True
    assert core.claim_workspace(task.id, holder="start") is False
    with pytest.raises(NotFound):
        core.claim_workspace("t_missing", holder="start")


def test_claims_from_many_connections_have_one_winner(tmp_path: Path) -> None:
    path = tmp_path / "race.db"
    seed = Core(connect(path))
    task = seed.create_task("t", "app")
    results: list[bool] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        c = Core(connect(path))
        barrier.wait()
        results.append(c.claim_workspace(task.id, holder="start"))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(True) == 1 and len(results) == 8


def test_owner_reclaims_idempotently_and_loser_cannot_release(core: Core) -> None:
    task, run = _task_and_run(core)
    assert core.claim_workspace(task.id, holder="resume", run_id=run.id) is True
    assert core.claim_workspace(task.id, holder="start") is False
    # a loser's cleanup (unbound claim) must not touch the owner's row
    assert core.release_workspace(task.id, run_id=None, reason="loser") is False
    held = core.held_reservation(task.id)
    assert held is not None and held.run_id == run.id


def test_stop_and_done_release_but_failed_and_idle_do_not(core: Core) -> None:
    for status, held in (
        ("stopped", False),
        ("done", False),
        ("failed", True),
        ("idle", True),
        ("running", True),
    ):
        task, _ = _task_and_run(core, status)
        assert (core.held_reservation(task.id) is not None) is held, status


def test_release_is_journaled_not_deleted(core: Core) -> None:
    task, run = _task_and_run(core)
    core.set_run_status(run.id, "stopped")
    rows = core.conn.execute("SELECT * FROM reservations").fetchall()
    assert len(rows) == 1 and rows[0]["release_reason"] == "run stopped"
    kinds = [e["kind"] for e in core.events_for("task", task.id)]
    assert "reservation.claimed" in kinds and "reservation.released" in kinds
    assert core.claim_workspace(task.id, holder="start") is True  # free again


def test_closing_the_task_releases_a_failed_runs_reservation(core: Core) -> None:
    task, _ = _task_and_run(core, "failed")
    core.set_task_status(task.id, "cancelled")
    assert core.held_reservation(task.id) is None


def test_reconcile_releases_stale_and_adopts_orphans(core: Core) -> None:
    unbound = core.create_task("a", "app")
    core.claim_workspace(unbound.id, holder="start")  # crash before create_run
    ended, run = _task_and_run(core)
    # simulate a run that ended without the release (older build / crash)
    core.conn.execute("UPDATE runs SET status='stopped' WHERE id=?", (run.id,))
    orphan = core.create_task("o", "app")
    live = core.create_run(orphan.id, "claude", "build", "claude-a", "/w", "b")
    assert core.held_reservation(orphan.id) is None  # legacy: run, no reservation
    touched = core.reconcile_reservations()
    assert set(touched) == {unbound.id, ended.id, orphan.id}
    assert core.held_reservation(unbound.id) is None
    assert core.held_reservation(ended.id) is None
    adopted = core.held_reservation(orphan.id)
    assert adopted is not None and adopted.run_id == live.id
    assert adopted.holder == "recovery"
    assert core.reconcile_reservations() == []  # idempotent


def test_reconcile_with_two_legacy_runs_on_one_task_keeps_the_oldest(
    core: Core,
) -> None:
    task = core.create_task("t", "app")
    first = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    core.reconcile_reservations()
    held = core.held_reservation(task.id)
    assert held is not None and held.run_id == first.id
    kinds = [e["kind"] for e in core.events_for("task", task.id)]
    assert "reservation.conflict" in kinds


def test_reconcile_prefers_a_live_run_over_an_older_failed_one(core: Core) -> None:
    task = core.create_task("t", "app")
    core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    failed = core.list_runs(task_id=task.id)[0]
    core.set_run_status(failed.id, "failed")
    running = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    core.set_run_status(running.id, "running")
    core.reconcile_reservations()
    held = core.held_reservation(task.id)
    assert held is not None and held.run_id == running.id


def test_reconcile_releases_a_closed_tasks_held_row_with_reason(core: Core) -> None:
    for status in ("done", "cancelled"):
        task, run = _task_and_run(core, "failed")
        # closed without the release (older build / crash)
        core.conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, task.id))
        assert core.reconcile_reservations() == [task.id]
        assert core.held_reservation(task.id) is None
        row = core.conn.execute(
            "SELECT release_reason FROM reservations WHERE task_id=?", (task.id,)
        ).fetchone()
        assert row["release_reason"] == "reconciled: task closed"
        released = [
            e
            for e in core.events_for("task", task.id)
            if e["kind"] == "reservation.released"
        ]
        assert released[-1]["reason"] == "reconciled: task closed"
        assert released[-1]["run_id"] == run.id


def test_raw_duplicate_held_row_violates_the_unique_index(core: Core) -> None:
    task = core.create_task("t", "app")
    core.claim_workspace(task.id, holder="start")
    with pytest.raises(sqlite3.IntegrityError):
        core.conn.execute(
            "INSERT INTO reservations (id, task_id, holder, claimed_at)"
            " VALUES ('dup', ?, 'start', 'now')",
            (task.id,),
        )


def test_closing_a_task_keeps_the_hold_while_a_run_is_live(core: Core) -> None:
    for status in ("running", "waiting", "starting"):
        task, run = _task_and_run(core, status)
        core.set_task_status(task.id, "cancelled")
        held = core.held_reservation(task.id)
        assert held is not None and held.run_id == run.id, status
        core.set_run_status(run.id, "stopped")  # the run ending frees it
        assert core.held_reservation(task.id) is None
