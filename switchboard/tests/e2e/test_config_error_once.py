# switchboard/tests/e2e/test_config_error_once.py (Pair Task 18)
"""A run that never got a session is restarted once (operator reports,
2026-10-19).

A build run sat `running` with no session for about 20 h, holding an account
slot.

Ways it can fail, written before the code:
7. a run with no session is never judged (the heartbeat's `session_gone`
   needs a session to have existed), or is judged before
   `heartbeat.session_start_seconds`, or is restarted forever instead of
   once (the second time is one interrupt).

031 Task 14: 1 to 6 (a validator that cannot run as configured is one
config-error question, never a correction) were Deliver's validate step and
went with it (Core runs no check for a composed task; `run_validation` has
no caller left). The run here is the Builder's manual run (a delivery's build
step before): a manual run restarts as a new run of its task.

The test owns one world of `artifacts/config_error_once.e2e.json`."""

from datetime import timedelta

from tests.e2e.m4_harness import World, pending_for, write_world_artifact

ARTIFACT = "config_error_once"


def _no_session(w: World, run_id: str) -> None:
    def go() -> None:
        with w.core.tx():
            w.core.conn.execute(
                "UPDATE runs SET session_id = NULL WHERE id = ?", (run_id,)
            )

    w.call(go)


def _task_runs(w: World, task_id: str) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT id, status FROM runs WHERE task_id = ? ORDER BY created_at, rowid",
            (task_id,),
        ).fetchall()
    )
    return [dict(r) for r in rows]


def _interrupts(w: World) -> list[str]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT event_kind FROM attention_items WHERE decision = 'interrupt'"
            " ORDER BY rowid"
        ).fetchall()
    )
    return [r["event_kind"] for r in rows]


def _crashes(w: World, task_id: str) -> list[str]:
    return [
        e["kind"]
        for e in w.call(w.core.events_for, "task", task_id)
        if e["kind"] in ("crash.first", "crash.second")
    ]


def test_never_started_restarts_once_then_one_interrupt(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.start()
    try:
        r = w.api(
            "POST",
            "/api/tasks",
            json={"title": "Never started", "repo": "app", "mode": "code",
                  "start": True},
        )  # fmt: skip
        assert r.status_code == 201, r.text
        task_id = r.json()["id"]
        [first] = w.wait(lambda: _task_runs(w, task_id), "the build run")
        _no_session(w, first["id"])
        w.clock.advance(timedelta(seconds=299))
        w.call(w.manager.check_stalls)
        w.settle()
        assert w.call(w.core.get_run, first["id"]).status == "running"  # not yet
        w.clock.advance(timedelta(seconds=2))
        w.call(w.manager.check_stalls)
        runs = w.wait(
            lambda: (
                (got := _task_runs(w, task_id))[1:]
                and got[-1]["status"] == "running"
                and got
            ),
            "the restarted run",
        )
        w.settle()
        old, new = runs
        assert old["status"] == "stopped"
        assert pending_for(w, new["id"]) is None
        assert _crashes(w, task_id) == ["crash.first"]
        assert _interrupts(w) == []
        # The restarted run never gets a session either: the second crash of
        # the task is one interrupt, never a third run.
        _no_session(w, new["id"])
        w.clock.advance(timedelta(seconds=301))
        w.call(w.manager.check_stalls)
        q = w.wait(lambda: pending_for(w, new["id"]), "the failure question")
        w.settle()
        assert q.kind == "failure" and q.body["error_kind"] == "crash"
        assert q.body["detail"] == "never_started"
        assert len(_task_runs(w, task_id)) == 2
        assert _interrupts(w) == ["crash.second"]
        w.record(
            "1 no session for 301 s -> restarted once; again -> one interrupt",
            runs=[x["status"] for x in _task_runs(w, task_id)],
            crashes=_crashes(w, task_id),
            interrupts=_interrupts(w),
        )
        write_world_artifact(w, ARTIFACT, "never_started")
    finally:
        w.stop()
