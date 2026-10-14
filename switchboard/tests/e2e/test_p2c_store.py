"""P2c Task 1: the helper request store, migration 18 and HelperSettings.

Ways it can fail, written before the code:
1. a terminal state changes afterwards (a done helper turns failed, a refused
   one turns running), or a result is overwritten;
2. a second child task is attached to one request, or one child task serves
   two requests (the unique index on child_task_id);
3. the counts are wrong: open_count must count only requested,
   waiting_capacity and running; total_count every request ever made;
4. a bad kind or state reaches the table (the CHECKs);
5. a bad `helpers` setting (max_per_task 99) is accepted, the defaults drift
   from the spec, or the error does not name the field;
6. rows are lost across a daemon restart.
"""

import sqlite3

import pytest
from pydantic import ValidationError

from switchboard.config import HelperSettings, load_config
from switchboard.helpers import store
from tests.e2e.p2c_harness import HelperWorld

ARTIFACT = "p2c_store"


def test_p2c_store(tmp_path, monkeypatch):
    w = HelperWorld(tmp_path, monkeypatch)
    w.start()
    try:
        parent = w.new_parent()
        child1 = w.call(lambda: w.core.create_task("c1", "app", body="x")).id
        child2 = w.call(lambda: w.core.create_task("c2", "app", body="x")).id
        now = w.clock()

        def tx(fn):
            def run():
                with w.core.tx() as conn:
                    return fn(conn)

            return w.call(run)

        def new(kind="review", brief="look"):
            return tx(
                lambda c: store.new_request_tx(
                    c,
                    parent_task_id=parent,
                    parent_run_id="run_x",
                    kind=kind,
                    brief=brief,
                    now=now,
                )
            )

        def move(helper_id, state, **kw):
            return tx(lambda c: store.set_state_tx(c, helper_id, state, now=now, **kw))

        def get(helper_id):
            return w.call(store.get, w.core.conn, helper_id)

        r1 = new()
        assert r1.state == "requested" and r1.child_task_id is None
        w.record("1 new request", row=w.helpers())

        assert move(r1.id, "running", child_task_id=child1) is True
        assert move(r1.id, "done", result="ok", seen_sha="a" * 40) is True
        for later in ("failed", "running", "timed_out"):
            assert move(r1.id, later, result="changed") is False
        row = get(r1.id)
        assert row.state == "done" and row.result == "ok"
        assert row.child_task_id == child1
        w.record("2 a terminal state never changes", row=row.state, result=row.result)

        r2 = new("research")
        assert move(r2.id, "running", child_task_id=child2) is True
        r3 = new("test")
        with pytest.raises(sqlite3.IntegrityError):
            move(r3.id, "running", child_task_id=child2)
        # a running request cannot be moved to running again with another child
        assert move(r2.id, "running", child_task_id=child1) is False
        assert get(r2.id).child_task_id == child2
        w.record(
            "3 one child per request, one request per child",
            r2_keeps_first_child=True,
            second_attach_refused=True,
            r3_state=get(r3.id).state,
        )

        move(r3.id, "waiting_capacity")
        r4 = new("implement")
        move(r4.id, "proposed", reason="tap")
        r5 = new()
        move(r5.id, "refused", reason="cap")
        # a proposal never runs without the tap; a running helper never turns
        # into a proposal
        assert move(r4.id, "running") is False
        assert move(r2.id, "proposed") is False
        assert get(r4.id).state == "proposed" and get(r2.id).state == "running"
        w.record(
            "4a proposed and running never cross",
            r4=get(r4.id).state,
            r2=get(r2.id).state,
        )
        opened = w.call(store.open_count, w.core.conn, parent)
        total = w.call(store.total_count, w.core.conn, parent)
        assert (opened, total) == (2, 5)
        assert w.call(store.open_count, w.core.conn, child1) == 0
        ids = [r.id for r in w.call(store.for_parent, w.core.conn, parent)]
        assert ids == [r1.id, r2.id, r3.id, r4.id, r5.id]
        w.record(
            "4 counts",
            open=opened,
            total=total,
            states=[r["state"] for r in w.helpers()],
        )

        with pytest.raises(sqlite3.IntegrityError):
            w.call(
                lambda: w.core.conn.execute(
                    "INSERT INTO helper_requests(id, parent_task_id, parent_run_id,"
                    " kind, brief, state, created_at, updated_at)"
                    " VALUES ('h_bad', ?, 'r', 'deploy', 'b', 'requested', 'x', 'x')",
                    (parent,),
                )
            )
        with pytest.raises(sqlite3.IntegrityError):
            w.call(
                lambda: w.core.conn.execute(
                    "INSERT INTO helper_requests(id, parent_task_id, parent_run_id,"
                    " kind, brief, state, created_at, updated_at)"
                    " VALUES ('h_bad2', ?, 'r', 'review', 'b', 'bogus', 'x', 'x')",
                    (parent,),
                )
            )
        w.record("5 a bad kind and a bad state are refused by the table")

        before = w.helpers()
        w.restart()
        assert w.helpers() == before
        w.record("6 rows survive a restart", rows=len(w.helpers()))
    finally:
        w.stop()

    d = HelperSettings()
    assert d.model_dump() == {
        "enabled": True,
        "max_per_task": 3,
        "max_open_per_task": 1,
        "timeout_minutes": 30,
        "wait_minutes": 10,
        "result_cap_chars": 8000,
        "brief_cap_chars": 4000,
    }
    w.record("7 defaults", defaults=d.model_dump())
    w.edit_settings(helpers={"max_per_task": 99})
    with pytest.raises(ValidationError) as err:
        load_config(w.cfg)
    assert "max_per_task" in str(err.value)
    w.record("8 bad config names the field", field="max_per_task")
    w.edit_settings(helpers={"max_per_tsk": 3})
    with pytest.raises(ValidationError) as err:
        load_config(w.cfg)
    assert "max_per_tsk" in str(err.value)
    w.record("9 a misspelled helpers key is rejected", field="max_per_tsk")
    w.write_artifact(ARTIFACT)
